"""Regression tests for whole-run semantic gates, affine alignment, and census scoping.

Pins the safety and availability invariants added for pixel-only whole-run replay
under display scaling, application zoom, font-size reflow, dark theme, lossy
codecs, and reordered worklists:

1. Banner/identity OCR token-boundary joins (2-10 tokens) and punctuation witness
   alignment keep exact hash equality and strict wrong-record refusal.
2. OCR candidate census scopes to ``anchor.identifier_region``'s column span and
   excludes the target's own live identifier lines, without missing true duplicate
   rows or duplicate banners.
3. ``render_scale`` normalizes reordered tables at non-100% display scaling while
   refusing same-viewport ``scale ~ 1.0`` blur and still halting font changes.
4. Bundle constellations round-trip, skip ``_model_grounded`` on recorded blank
   input fields, and keep ``_ocr_click_point`` aligned to layout scale rather than
   single-word font width.
5. Relative/semantic ``region_stable`` checks and unchanged-pixel OCR jitter
   filtering in typed-input readback preserve wrong-record and modal halts.
"""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image, ImageDraw

from openadapt_flow.ir import (
    ActionKind,
    Anchor,
    Resolution,
    Step,
    Workflow,
)
from openadapt_flow.runtime import constellation_grounder as cg_mod
from openadapt_flow.runtime import identity as id_mod
from openadapt_flow.runtime import identity_template as itmpl
from openadapt_flow.runtime import render_scale as rs
from openadapt_flow.runtime.grounder import FallbackGrounder
from openadapt_flow.runtime.replayer import Replayer
from openadapt_flow.runtime.resolver import (
    LookAlikeTargetsRefused,
    _ocr_click_point,
    resolve,
)
from openadapt_flow.vision.ocr import OcrLine


def _png(
    width: int = 400, height: int = 300, color: tuple[int, int, int] = (240, 240, 240)
) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. Identity token-boundary joins and punctuation witness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "observed",
    [
        "Activerecord:AdaLovelaceMRN36428",
        "Activerecord:AdaLovelaceMRN 36428",
        "Active record:Ada Lovelace MRN 36428",
        "Active record: Ada Lovelace MRN 36428",
    ],
)
def test_glued_banner_verifies_when_live_ocr_splits_into_many_tokens(
    observed: str,
) -> None:
    recorded = "Activerecord:AdaLovelaceMRN36428"
    tmpl = itmpl.build_identity_template(recorded)
    assert tmpl is not None
    assert itmpl.verify_template_identity(tmpl, observed).status == "verified"
    assert id_mod.verify_target_identity(recorded, observed).status == "verified"


@pytest.mark.parametrize(
    "wrong_observed",
    [
        "Active record: Grace Hopper MRN 48213",
        "Active record: Ada Lovelace MRN 36429",
        "Active record: Ada",
    ],
)
def test_glued_banner_still_refuses_wrong_or_truncated_record(
    wrong_observed: str,
) -> None:
    recorded = "Activerecord:AdaLovelaceMRN36428"
    tmpl = itmpl.build_identity_template(recorded)
    assert tmpl is not None
    assert itmpl.verify_template_identity(tmpl, wrong_observed).status != "verified"
    assert id_mod.verify_target_identity(recorded, wrong_observed).status != "verified"


def test_standalone_punctuation_and_multi_digit_joins_never_verify() -> None:
    recorded_punct = "Ref: RC.79284 Ashford Jane"
    tmpl_punct = itmpl.build_identity_template(recorded_punct)
    assert tmpl_punct is not None
    assert (
        itmpl.verify_template_identity(
            tmpl_punct, "Ref: RC . 79284 Ashford Jane"
        ).status
        != "verified"
    )
    assert (
        id_mod.verify_target_identity(
            recorded_punct, "Ref: RC . 79284 Ashford Jane"
        ).status
        != "verified"
    )

    recorded_digits = "15foo47 Ashford Jane"
    tmpl_digits = itmpl.build_identity_template(recorded_digits)
    assert tmpl_digits is not None
    assert (
        itmpl.verify_template_identity(tmpl_digits, "15 foo 47 Ashford Jane").status
        == "abstain"
    )
    assert (
        id_mod.verify_target_identity(recorded_digits, "15 foo 47 Ashford Jane").status
        == "abstain"
    )


# ---------------------------------------------------------------------------
# 2. Scoped OCR candidate census
# ---------------------------------------------------------------------------


def _census_replayer(lines: list[OcrLine]) -> Replayer:
    vision = SimpleNamespace(ocr=lambda png, region=None: list(lines))
    backend = SimpleNamespace(viewport=(1280, 800))
    return Replayer(backend, vision=vision, poll_interval_s=0.0)


def test_ocr_census_scopes_to_banner_and_does_not_double_count_self() -> None:
    banner_tmpl = itmpl.build_identity_template("Activerecord:AdaLovelaceMRN36428")
    assert banner_tmpl is not None
    step = Step(
        id="step_005",
        intent="click attach",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="t.png",
            region=(204, 0, 160, 64),
            click_point=(284, 22),
            identifier_region=(687, 112, 564, 39),
            identity_template=banner_tmpl,
        ),
    )
    lines = [
        OcrLine(text="Riverside Clinic", region=(12, 12, 140, 20), confidence=0.99),
        # Banner at y=123..140 in right pane, plus a nearby worklist row at y=145..165
        # whose 39px probe window would previously re-read the banner itself.
        OcrLine(
            text="Active record: Ada Lovelace MRN 36428",
            region=(699, 123, 316, 17),
            confidence=0.99,
        ),
        OcrLine(text="Grace Hopper", region=(24, 145, 100, 20), confidence=0.99),
        OcrLine(text="Ada Lovelace", region=(24, 228, 100, 22), confidence=0.99),
        OcrLine(text="MRN 36428", region=(234, 229, 90, 20), confidence=0.99),
    ]
    replayer = _census_replayer(lines)
    res = Resolution(rung="template", point=(284, 22), confidence=1.0, elapsed_ms=1.0)
    decision = replayer._ocr_census(step, res, b"", {}, Workflow(name="wf"))
    assert decision.verdict == "unique"
    assert decision.candidate_count == 1


def test_ocr_census_still_halts_on_duplicate_row_in_same_column_span() -> None:
    row_tmpl = itmpl.build_identity_template("Ada Lovelace MRN 36428")
    assert row_tmpl is not None
    step = Step(
        id="step_000",
        intent="open row",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="t.png",
            region=(231, 225, 97, 28),
            click_point=(522, 238),
            identifier_region=(17, 216, 640, 43),
            identity_template=row_tmpl,
        ),
    )
    lines = [
        OcrLine(text="Ada Lovelace", region=(24, 228, 100, 20), confidence=0.99),
        OcrLine(text="MRN 36428", region=(234, 229, 90, 20), confidence=0.99),
        # Second identical row in the same worklist column span.
        OcrLine(text="Ada Lovelace", region=(24, 280, 100, 20), confidence=0.99),
        OcrLine(text="MRN 36428", region=(234, 281, 90, 20), confidence=0.99),
    ]
    replayer = _census_replayer(lines)
    res = Resolution(rung="ocr", point=(522, 238), confidence=1.0, elapsed_ms=1.0)
    decision = replayer._ocr_census(step, res, b"", {}, Workflow(name="wf"))
    assert decision.verdict == "ambiguous"
    assert decision.candidate_count == 2


# ---------------------------------------------------------------------------
# 3. Render scale on reordered tables and live affine estimate
# ---------------------------------------------------------------------------


def test_render_scale_estimates_whole_session_scale_on_reordered_table() -> None:
    scale = 1.5
    chrome = [
        ((80.0, 22.0), (120.0, 18.0)),
        ((1180.0, 22.0), (90.0, 18.0)),
        ((90.0, 82.0), (140.0, 18.0)),
        ((740.0, 82.0), (120.0, 18.0)),
        ((740.0, 410.0), (85.0, 18.0)),
    ]
    rows = [((80.0, 150.0 + i * 40.0), (100.0, 18.0)) for i in range(10)]
    perm = [5, 0, 6, 1, 7, 2, 8, 3, 9, 4]
    matches: list[rs.LandmarkMatch] = []
    for (rx, ry), (rw, rh) in chrome:
        matches.append(
            rs.LandmarkMatch(
                recorded=(rx, ry),
                live=(rx * scale, ry * scale),
                recorded_size=(rw, rh),
                live_size=(rw * scale, rh * scale),
            )
        )
    for idx, ((rx, ry), (rw, rh)) in enumerate(rows):
        new_y = 150.0 + perm[idx] * 40.0
        matches.append(
            rs.LandmarkMatch(
                recorded=(rx, ry),
                live=(rx * scale, new_y * scale),
                recorded_size=(rw, rh),
                live_size=(rw * scale, rh * scale),
            )
        )
    tr, reason = rs.estimate_render_transform(
        matches, recorded_viewport=(1280, 800), live_viewport=(1920, 1200)
    )
    assert tr is not None, reason
    assert tr.scale == pytest.approx(1.5, abs=1e-3)
    assert tr.offset == (0.0, 0.0)


def test_render_scale_rejects_same_viewport_font_shift_near_unity() -> None:
    pts = [
        (80.0, 22.0),
        (1180.0, 22.0),
        (90.0, 200.0),
        (740.0, 200.0),
        (740.0, 500.0),
    ]
    matches = [
        rs.LandmarkMatch(recorded=(x, y), live=(x * 1.002 + 9.0, y * 1.002 + 4.0))
        for x, y in pts
    ]
    tr, reason = rs.estimate_render_transform(
        matches, recorded_viewport=(1280, 800), live_viewport=(1280, 800)
    )
    assert tr is None
    assert reason == "recorded geometry"


def test_live_affine_estimate_distinguishes_zoom_from_font_growth() -> None:
    salt = "ab" * 16
    rec = [
        OcrLine(text="Riverside Clinic", region=(12, 12, 140, 20), confidence=0.99),
        OcrLine(text="Front desk 2", region=(1150, 12, 100, 20), confidence=0.99),
        OcrLine(text="Appointment", region=(680, 72, 120, 20), confidence=0.99),
        OcrLine(text="Sign note", region=(860, 390, 90, 20), confidence=0.99),
    ]
    entries = rs.scale_landmark_set(rec, salt_hex=salt)
    zoomed = [
        OcrLine(
            text=ln.text,
            region=tuple(int(round(v * 1.25)) for v in ln.region),
            confidence=0.99,
        )
        for ln in rec
    ]
    aff_zoom = rs.estimate_live_affine(entries, zoomed, salt_hex=salt)
    assert aff_zoom is not None
    assert aff_zoom.matched == 4
    assert aff_zoom.scale == pytest.approx(1.25, abs=0.02)

    wider_font = [
        OcrLine(
            text=ln.text,
            region=(
                ln.region[0],
                ln.region[1],
                int(round(ln.region[2] * 1.25)),
                int(round(ln.region[3] * 1.2)),
            ),
            confidence=0.99,
        )
        for ln in rec
    ]
    aff_font = rs.estimate_live_affine(entries, wider_font, salt_hex=salt)
    assert aff_font is not None
    assert aff_font.matched == 4
    assert aff_font.scale == pytest.approx(1.0, abs=0.02)


# ---------------------------------------------------------------------------
# 4. Constellation bundle persistence, blank-field abstention, and layout-scaled OCR offset
# ---------------------------------------------------------------------------


def test_constellation_bundle_round_trip_and_invalid_input() -> None:
    constellation = cg_mod.TargetConstellation(
        tokens=[
            cg_mod.ConstellationToken(
                text="Visit",
                norm_text="visit",
                dx_norm=-5.0,
                dy_norm=-1.5,
                weight=0.8,
                is_immediate_label=True,
            )
        ],
        median_token_height=18.0,
        target_w_norm=8.0,
        target_h_norm=2.5,
        intent="step_001",
        target_is_blank=True,
    )
    raw = cg_mod.dump_bundle_constellations({"step_001": constellation})
    loaded = cg_mod.load_bundle_constellations(raw)
    assert loaded == {"step_001": constellation}
    assert cg_mod.load_bundle_constellations(b"not-json") == {}
    assert cg_mod.load_bundle_constellations(None) == {}


def test_ocr_click_point_uses_layout_scale_over_widened_font_width() -> None:
    anchor = Anchor(
        template="t.png",
        region=(231, 225, 97, 28),
        click_point=(522, 238),
        ocr_text="MRN 36428",
    )
    # Font +4px widens "MRN 36428" by 1.25x inside a fixed-width table.
    match = SimpleNamespace(point=(303, 245), region=(248, 235, 111, 23))
    # Without layout_scale, text width ratio overshoots to ~605 (del-2).
    unconstrained = _ocr_click_point(anchor, match)
    assert unconstrained[0] > 580
    # With layout_scale=1.0, click stays centered on edit-2 (~546).
    aligned = _ocr_click_point(anchor, match, layout_scale=1.0)
    assert 535 <= aligned[0] <= 555


def test_blank_constellation_skips_local_model_while_non_blank_duplicates_refuse() -> (
    None
):
    class _DupModel:
        MAY_EGRESS = False

        def locate_anchor(self, screen_png: bytes, template_png: bytes) -> list[Any]:
            return [
                SimpleNamespace(region=(50, 50, 40, 40), scale=1.0, score=0.95),
                SimpleNamespace(region=(250, 50, 40, 40), scale=1.0, score=0.95),
            ]

        def locate(self, screen_png: bytes, intent: str, ocr_text: Any = None) -> None:
            return None

    class _FakeCG:
        MAY_EGRESS = False

        def __init__(self, blank: bool) -> None:
            self._blank = blank

        def has_constellation(self, intent: str, ocr_text: Any = None) -> bool:
            return True

        def is_blank_target(self, intent: str, ocr_text: Any = None) -> bool:
            return self._blank

        def locate(self, screen_png: bytes, intent: str, ocr_text: Any = None) -> Any:
            return SimpleNamespace(
                point=(120, 120), region=(100, 100, 40, 40), confidence=0.88
            )

    vision = SimpleNamespace(
        find_template=lambda *a, **k: None,
        find_text=lambda *a, **k: None,
    )
    anchor = Anchor(template="t.png", region=(100, 100, 40, 40), click_point=(120, 120))
    screen = _png()

    # Blank input field skips _model_grounded and resolves via constellation.
    res_blank = resolve(
        anchor,
        screen,
        vision,
        FallbackGrounder([_DupModel(), _FakeCG(blank=True)]),
        "click note",
        template_png=b"crop",
        viewport=(400, 300),
        step_id="step_003",
    )
    assert res_blank is not None
    assert res_blank[0].point == (120, 120)
    assert res_blank[0].rung == "grounder"

    # Non-blank duplicate icon still raises LookAlikeTargetsRefused.
    with pytest.raises(LookAlikeTargetsRefused):
        resolve(
            anchor,
            screen,
            vision,
            FallbackGrounder([_DupModel(), _FakeCG(blank=False)]),
            "click icon",
            template_png=b"crop",
            viewport=(400, 300),
            step_id="step_005",
        )


# ---------------------------------------------------------------------------
# 5. Semantic region_stable and unchanged-pixel OCR jitter filtering
# ---------------------------------------------------------------------------


def test_semantic_region_match_checks_digits_polarity_and_non_text_abstention() -> None:
    def _replayer_for(rec_text: str, live_text: str) -> Replayer:
        def _ocr(png: bytes, region: Any = None) -> list[OcrLine]:
            txt = rec_text if png == b"TEMPLATE" else live_text
            return (
                [OcrLine(text=txt, region=(10, 10, 100, 20), confidence=0.99)]
                if txt
                else []
            )

        vision = SimpleNamespace(ocr=_ocr)
        return Replayer(SimpleNamespace(viewport=(1280, 800)), vision=vision)

    frame = _png(1280, 800)
    assert _replayer_for(
        "Summary attached: yes", "Summary attached: yes"
    )._semantic_region_match(frame, b"TEMPLATE", (655, 280, 602, 80))
    # Polarity flip must fail.
    assert not _replayer_for(
        "Summary attached: yes", "Summary attached: no"
    )._semantic_region_match(frame, b"TEMPLATE", (655, 280, 602, 80))
    # Wrong MRN digit must fail.
    assert not _replayer_for(
        "Active record: Ada Lovelace MRN 36428",
        "Active record: Ada Lovelace MRN 48213",
    )._semantic_region_match(frame, b"TEMPLATE", (668, 94, 377, 76))
    # Purely graphical (no OCR text) crop must fail (abstains).
    assert not _replayer_for("", "anything")._semantic_region_match(
        frame, b"TEMPLATE", (40, 120, 520, 260)
    )


def test_typed_input_landed_ignores_unchanged_pixel_ocr_jitter_but_halts_on_real_change() -> (
    None
):
    before = Image.new("RGB", (600, 240), (255, 255, 255))
    after_clean = before.copy()
    ImageDraw.Draw(after_clean).rectangle((320, 100, 480, 130), fill=(20, 20, 20))
    after_modal = after_clean.copy()
    ImageDraw.Draw(after_modal).rectangle((20, 20, 180, 50), fill=(200, 20, 20))

    def _to_bytes(im: Image.Image) -> bytes:
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()

    before_png = _to_bytes(before)
    after_clean_png = _to_bytes(after_clean)
    after_modal_png = _to_bytes(after_modal)

    import openadapt_flow.vision as real_vision

    def _make_replayer(after_png: bytes) -> Replayer:
        def _fake_ocr(png: bytes, region: Any = None) -> list[OcrLine]:
            if png == before_png:
                return [
                    OcrLine(
                        text="Today's worknst",
                        region=(20, 20, 160, 30),
                        confidence=0.95,
                    )
                ]
            return [
                OcrLine(
                    text="Today's workhst", region=(20, 20, 160, 30), confidence=0.95
                ),
                OcrLine(
                    text="Intake consultation",
                    region=(320, 100, 160, 30),
                    confidence=0.99,
                ),
            ]

        vis = SimpleNamespace(
            ocr=_fake_ocr,
            pixels_changed=real_vision.pixels_changed,
        )
        backend = SimpleNamespace(viewport=(600, 240), screenshot=lambda: after_png)
        rep = Replayer(backend, vision=vis, poll_interval_s=0.0)
        rep._settle_seeded = lambda *a, **k: after_png  # type: ignore[method-assign]
        return rep

    # Unchanged left-panel pixels with 1-char OCR jitter: passes.
    landed_clean, changed_clean = _make_replayer(after_clean_png)._typed_input_landed(
        "Intake consultation", (400, 115), before_png
    )
    assert landed_clean is True and changed_clean is True

    # Real pixel change at (20, 20, 160, 30) (modal / record switch): still halts.
    landed_modal, changed_modal = _make_replayer(after_modal_png)._typed_input_landed(
        "Intake consultation", (400, 115), before_png
    )
    assert landed_modal is False and changed_modal is True


# ---------------------------------------------------------------------------
# 6. Auto-loaded bundle ConstellationGrounder and masked password readback
# ---------------------------------------------------------------------------


def test_resolve_effective_grounder_autoloads_bundle_constellations_when_grounder_is_none(
    tmp_path: Any,
) -> None:
    from openadapt_flow.runtime import semantic_gates as sg_mod

    constellation = cg_mod.TargetConstellation(
        tokens=[
            cg_mod.ConstellationToken(
                text="Password",
                norm_text="password",
                dx_norm=-4.0,
                dy_norm=0.0,
                weight=0.9,
                is_immediate_label=True,
            )
        ],
        median_token_height=16.0,
        target_w_norm=8.0,
        target_h_norm=2.0,
        intent="step_000",
    )
    with_cg = tmp_path / "with_cg"
    (with_cg / "templates").mkdir(parents=True)
    (with_cg / cg_mod.CONSTELLATION_ASSET).write_bytes(
        cg_mod.dump_bundle_constellations({"step_000": constellation})
    )
    without_cg = tmp_path / "without_cg"
    (without_cg / "templates").mkdir(parents=True)

    vision = SimpleNamespace(ocr=lambda png, region=None: [])
    wf = Workflow(name="wf")

    rep_with = Replayer(SimpleNamespace(viewport=(1440, 900)), vision=vision)
    assert rep_with.grounder is None
    eff = sg_mod.resolve_effective_grounder(rep_with, with_cg, wf)
    assert isinstance(eff, cg_mod.ConstellationGrounder)
    assert sg_mod.has_semantic_grounder(eff)
    assert sg_mod.effective_grounder_for_replayer(rep_with, with_cg) is eff
    # Viewport reflow enables semantic layout drift; same viewport or render_scale=False stays strict.
    assert sg_mod.should_use_semantic_layout_drift(
        rep_with,
        with_cg,
        wf,
        recorded_viewport=(1280, 800),
        live_viewport=(1440, 900),
    )
    assert not sg_mod.should_use_semantic_layout_drift(
        rep_with,
        with_cg,
        wf,
        recorded_viewport=(1280, 800),
        live_viewport=(1280, 800),
    )
    rep_opt_out = Replayer(
        SimpleNamespace(viewport=(1440, 900)), vision=vision, render_scale=False
    )
    assert not sg_mod.should_use_semantic_layout_drift(
        rep_opt_out,
        with_cg,
        wf,
        recorded_viewport=(1280, 800),
        live_viewport=(1440, 900),
    )

    rep_without = Replayer(SimpleNamespace(viewport=(1440, 900)), vision=vision)
    assert sg_mod.resolve_effective_grounder(rep_without, without_cg, wf) is None
    assert not sg_mod.should_use_semantic_layout_drift(
        rep_without,
        without_cg,
        wf,
        recorded_viewport=(1280, 800),
        live_viewport=(1440, 900),
    )


def test_masked_password_step_passes_pixel_delta_while_normal_field_requires_ocr(
    tmp_path: Any,
) -> None:
    from openadapt_flow.runtime import semantic_gates as sg_mod
    from openadapt_flow.vision import pixels_changed as real_pixels_changed

    click_pw = Step(
        id="step_000",
        intent="click 'Password'",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/pw.png",
            region=(100, 100, 120, 28),
            click_point=(160, 114),
            ocr_text="Password",
        ),
    )
    type_pw_param = Step(
        id="step_001",
        intent="type <password>",
        action=ActionKind.TYPE,
        param="password",
    )
    type_pw_after_click = Step(
        id="step_001",
        intent="type value",
        action=ActionKind.TYPE,
        param="val",
    )
    click_note = Step(
        id="step_000",
        intent="click 'Note'",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/note.png",
            region=(100, 100, 120, 28),
            click_point=(160, 114),
            ocr_text="Note",
        ),
    )
    type_note = Step(
        id="step_001",
        intent="type <note>",
        action=ActionKind.TYPE,
        param="note",
    )

    assert sg_mod.is_masked_type_step(
        type_pw_param, Workflow(name="wf", steps=[click_pw, type_pw_param]), 1
    )
    assert sg_mod.is_masked_type_step(
        type_pw_after_click,
        Workflow(name="wf", steps=[click_pw, type_pw_after_click]),
        1,
    )
    assert not sg_mod.is_masked_type_step(
        type_note, Workflow(name="wf", steps=[click_note, type_note]), 1
    )

    before_im = Image.new("RGB", (400, 240), (255, 255, 255))
    after_im = before_im.copy()
    # Masked password dots rendered inside the field box: pixels change, no readable words.
    ImageDraw.Draw(after_im).ellipse((135, 110, 143, 118), fill=(10, 10, 10))
    ImageDraw.Draw(after_im).ellipse((148, 110, 156, 118), fill=(10, 10, 10))
    ImageDraw.Draw(after_im).ellipse((161, 110, 169, 118), fill=(10, 10, 10))
    ImageDraw.Draw(after_im).ellipse((174, 110, 182, 118), fill=(10, 10, 10))

    def _to_bytes(im: Image.Image) -> bytes:
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()

    before_png = _to_bytes(before_im)
    after_png = _to_bytes(after_im)

    class _MaskBackend:
        viewport = (400, 240)

        def __init__(self) -> None:
            self.typed = False

        def screenshot(self) -> bytes:
            return after_png if self.typed else before_png

        def click(self, x: int, y: int, *, double: bool = False) -> None:
            return None

        def type_text(self, text: str) -> None:
            self.typed = True

    class _MaskVision:
        def find_template(self, *a: Any, **k: Any) -> Any:
            return SimpleNamespace(
                point=(160, 114), region=(100, 100, 120, 28), confidence=0.99
            )

        def ocr(self, png: bytes, region: Any = None) -> list[OcrLine]:
            return []

        def pixels_changed(
            self, b: bytes, a: bytes, *, region: Any = None, **k: Any
        ) -> bool:
            return real_pixels_changed(b, a, region=region)

        def wait_settled(self, backend: Any, *a: Any, **k: Any) -> bytes:
            return backend.screenshot()

    bdir = tmp_path / "bundle"
    (bdir / "templates").mkdir(parents=True)
    (bdir / "templates" / "pw.png").write_bytes(_png(120, 28))
    (bdir / "templates" / "note.png").write_bytes(_png(120, 28))

    pw_wf = Workflow(name="pw", steps=[click_pw, type_pw_param])
    pw_report = Replayer(_MaskBackend(), vision=_MaskVision(), poll_interval_s=0.0).run(
        pw_wf, params={"password": "pass"}, bundle_dir=bdir, run_dir=tmp_path / "r1"
    )
    assert pw_report.success, [r.error for r in pw_report.results if r.error]
    assert pw_report.results[1].input_verified is True

    note_wf = Workflow(name="note", steps=[click_note, type_note])
    note_report = Replayer(
        _MaskBackend(), vision=_MaskVision(), poll_interval_s=0.0
    ).run(note_wf, params={"note": "pass"}, bundle_dir=bdir, run_dir=tmp_path / "r2")
    assert not note_report.success
    assert note_report.results[1].input_verified is False
