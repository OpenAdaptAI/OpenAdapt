"""Production wiring and safety tests for #3028 RDP helpers (Causes 2 & 4).

Verifies:
1. ``resolve_postcondition_region`` in ``Replayer._check_postconditions`` handles
   anchor-relative regions across reflow and 150% zoom without double-scaling
   (correct live location passes; double-scaled wrong location fails).
2. ``_resolved_target_box`` uses trustworthy live matched geometry
   (``structural_handle.region``, ``visual_evidence.matched_region``, or scaled
   template rung) and refuses ambiguous OCR/geometry bounds.
3. ``prune_transient_autoselect_checks`` operates on both linear steps and
   induced ``Program`` graphs (where ``target_param`` lives), never prunes
   consequential/irreversible/risk-review steps, and never prunes checks tied
   to unrelated parameters.
"""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw

from openadapt_flow import vision
from openadapt_flow.compiler.auto_select_guard import (
    prune_transient_autoselect_checks,
)
from openadapt_flow.ir import (
    ActionKind,
    Anchor,
    ParamSpec,
    Postcondition,
    PostconditionKind,
    ProgramGraph,
    Relation,
    State,
    StateKind,
    Step,
    Transition,
    Workflow,
)
from openadapt_flow.runtime.replayer import Replayer


def _make_frame(width: int, height: int, box: tuple[int, int, int, int]) -> bytes:
    img = Image.new("RGB", (width, height), (245, 247, 250))
    draw = ImageDraw.Draw(img)
    x, y, w, h = box
    draw.rectangle(
        [x, y, x + w, y + h], fill=(30, 90, 180), outline=(10, 20, 40), width=3
    )
    draw.line([x + 6, y + 6, x + w - 6, y + h - 6], fill=(255, 255, 255), width=3)
    draw.line([x + 6, y + h - 6, x + w - 6, y + 6], fill=(255, 220, 40), width=3)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _crop_png(frame_png: bytes, region: tuple[int, int, int, int]) -> bytes:
    img = Image.open(io.BytesIO(frame_png))
    x, y, w, h = region
    buf = io.BytesIO()
    img.crop((x, y, x + w, y + h)).save(buf, format="PNG")
    return buf.getvalue()


class _FakeBackend:
    def __init__(self, frame: bytes, viewport: tuple[int, int]) -> None:
        self._frame = frame
        self.viewport = viewport

    def screenshot(self) -> bytes:
        return self._frame


def test_replayer_evaluates_anchor_relative_postcondition_across_reflow(
    tmp_path: Path,
) -> None:
    rec_frame = _make_frame(1280, 720, (100, 120, 80, 40))
    expected_phash = vision.phash_png(rec_frame, region=(100, 120, 80, 40))
    live_frame = _make_frame(1440, 900, (420, 310, 80, 40))

    step = Step(
        id="step_001",
        intent="Click reflowed target control",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/step_001.png",
            click_point=(140, 140),
            region=(100, 120, 80, 40),
        ),
        expect=[
            Postcondition(
                kind=PostconditionKind.REGION_STABLE,
                region=(0, 0, 80, 40),
                phash=expected_phash,
                phash_tolerance=4,
                timeout_s=0.1,
                anchor_relative=True,
            )
        ],
    )

    replayer = Replayer(backend=_FakeBackend(live_frame, (1440, 900)), vision=vision)

    # Case 1: Template rung with resolved live point -> PASSES
    live_result = SimpleNamespace(
        resolution=SimpleNamespace(
            rung="template",
            point=(460, 330),
            structural_handle=None,
            visual_evidence=None,
        )
    )
    ok, _frame, failed = replayer._check_postconditions(
        step, live_frame, tmp_path, {}, result=live_result
    )
    assert ok is True
    assert failed == []

    # Case 2: OCR rung without explicit visual_evidence.matched_region -> REFUSED (ambiguous geometry)
    ocr_no_bounds = SimpleNamespace(
        resolution=SimpleNamespace(
            rung="ocr",
            point=(460, 330),
            structural_handle=None,
            visual_evidence=None,
        )
    )
    ok_ocr_none, _f, failed_ocr = replayer._check_postconditions(
        step, live_frame, tmp_path, {}, result=ocr_no_bounds
    )
    assert ok_ocr_none is False
    assert len(failed_ocr) == 1

    # Case 3: OCR rung WITH explicit visual_evidence.matched_region -> PASSES
    ocr_with_bounds = SimpleNamespace(
        resolution=SimpleNamespace(
            rung="ocr",
            point=(460, 330),
            structural_handle=None,
            visual_evidence=SimpleNamespace(matched_region=(420, 310, 80, 40)),
        )
    )
    ok_ocr_ev, _f2, failed_ev = replayer._check_postconditions(
        step, live_frame, tmp_path, {}, result=ocr_with_bounds
    )
    assert ok_ocr_ev is True
    assert failed_ev == []

    # Case 4: Missing resolution -> FAILS safely
    no_res = SimpleNamespace(resolution=None)
    ok_missing, _f3, failed_missing = replayer._check_postconditions(
        step, live_frame, tmp_path, {}, result=no_res
    )
    assert ok_missing is False
    assert len(failed_missing) == 1

    # Case 5: Out-of-frame shifted region -> FAILS safely
    oob_res = SimpleNamespace(
        resolution=SimpleNamespace(
            rung="template",
            point=(1430, 895),
            structural_handle=None,
            visual_evidence=None,
        )
    )
    ok_oob, _f4, failed_oob = replayer._check_postconditions(
        step, live_frame, tmp_path, {}, result=oob_res
    )
    assert ok_oob is False
    assert len(failed_oob) == 1


def test_anchor_relative_postcondition_150pct_zoom_does_not_double_scale(
    tmp_path: Path,
) -> None:
    """P1-2 regression: 150% zoomed template must pass at (600,450) and fail at (900,675)."""
    rec_frame = _make_frame(1280, 720, (400, 300, 80, 40))
    tmpl_bytes = _crop_png(rec_frame, (400, 300, 80, 40))
    tmpl_dir = tmp_path / "templates"
    tmpl_dir.mkdir(parents=True, exist_ok=True)
    (tmpl_dir / "pc_001.png").write_bytes(tmpl_bytes)

    # Render live frames scaled 1.5x: correct box at (600, 450, 120, 60) vs
    # wrong double-scaled box at (900, 675, 120, 60)
    def _scaled_live_frame(box: tuple[int, int, int, int]) -> bytes:
        base = Image.new("RGB", (1920, 1080), (245, 247, 250))
        scaled_patch = Image.open(io.BytesIO(tmpl_bytes)).resize(
            (box[2], box[3]), Image.Resampling.BILINEAR
        )
        base.paste(scaled_patch, (box[0], box[1]))
        buf = io.BytesIO()
        base.save(buf, format="PNG")
        return buf.getvalue()

    correct_live = _scaled_live_frame((600, 450, 120, 60))
    double_scaled_wrong = _scaled_live_frame((900, 675, 120, 60))

    step = Step(
        id="step_zoom",
        intent="Click zoomed target",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/pc_001.png",
            click_point=(440, 320),
            region=(400, 300, 80, 40),
        ),
        expect=[
            Postcondition(
                kind=PostconditionKind.REGION_STABLE,
                region=(0, 0, 80, 40),
                phash="0" * 16,  # force template/scaled-region path
                phash_tolerance=0,
                template="templates/pc_001.png",
                timeout_s=0.1,
                anchor_relative=True,
            )
        ],
    )
    # Structural target box at live 1.5x coordinates -> _uniform_page_scale derives 1.5
    live_res = SimpleNamespace(
        resolution=SimpleNamespace(
            rung="structural",
            point=(660, 480),
            structural_handle=SimpleNamespace(region=(600, 450, 120, 60)),
            visual_evidence=None,
        )
    )

    rep_ok = Replayer(backend=_FakeBackend(correct_live, (1920, 1080)), vision=vision)
    ok_live, _, failed_live = rep_ok._check_postconditions(
        step, correct_live, tmp_path, {}, result=live_res
    )
    assert ok_live is True
    assert failed_live == []

    rep_bad = Replayer(
        backend=_FakeBackend(double_scaled_wrong, (1920, 1080)), vision=vision
    )
    ok_wrong, _, failed_wrong = rep_bad._check_postconditions(
        step, double_scaled_wrong, tmp_path, {}, result=live_res
    )
    assert ok_wrong is False
    assert len(failed_wrong) == 1


def test_prune_transient_autoselect_checks_in_induced_program_and_guards_safety() -> (
    None
):
    """P1-1 & P1-4: Prune in induced Program graphs while protecting consequential & unrelated checks."""
    search_step = Step(
        id="body_search",
        intent="Search patient",
        action=ActionKind.CLICK,
        risk="reversible",
        expect=[
            Postcondition(
                kind=PostconditionKind.TEXT_PRESENT,
                text="Patient: Neil Sorenson",
                exact=False,
            ),
            Postcondition(
                kind=PostconditionKind.TEXT_PRESENT,
                text="Team: Cardiology-Alpha",
                exact=False,
            ),
            Postcondition(
                kind=PostconditionKind.TEXT_PRESENT,
                text="No matching patients found",
                exact=True,
            ),
        ],
    )
    select_step = Step(
        id="body_select_row",
        intent="Select target patient row",
        action=ActionKind.CLICK,
        target_param="patient",
        anchor=Anchor(
            template="templates/row.png",
            region=(10, 10, 100, 20),
            click_point=(60, 20),
            ocr_text="Neil Sorenson",
        ),
    )
    save_step = Step(
        id="body_save_write",
        intent="Save patient record",
        action=ActionKind.CLICK,
        risk="irreversible",
        expect=[
            Postcondition(
                kind=PostconditionKind.TEXT_PRESENT,
                text="Saved Patient: Neil Sorenson",
                exact=False,
            )
        ],
    )
    follow_select = Step(
        id="body_next_select",
        intent="Select next row",
        action=ActionKind.CLICK,
        target_param="patient",
        anchor=Anchor(
            template="templates/row2.png",
            region=(10, 40, 100, 20),
            click_point=(60, 50),
            ocr_text="Neil Sorenson",
        ),
    )

    program = ProgramGraph(
        entry="s_search",
        states={
            "s_search": State(
                id="s_search",
                kind=StateKind.ACTION,
                step=search_step,
                transitions=[Transition(target="s_select")],
            ),
            "s_select": State(
                id="s_select",
                kind=StateKind.ACTION,
                step=select_step,
                transitions=[Transition(target="s_save")],
            ),
            "s_save": State(
                id="s_save",
                kind=StateKind.ACTION,
                step=save_step,
                transitions=[Transition(target="s_follow")],
            ),
            "s_follow": State(
                id="s_follow",
                kind=StateKind.ACTION,
                step=follow_select,
                transitions=[Transition(target="done")],
            ),
            "done": State(id="done", kind=StateKind.TERMINAL),
        },
    )
    workflow = Workflow(
        name="induced-patient-worklist",
        program=program,
        param_specs={
            "patient": ParamSpec(name="patient", example="Neil Sorenson"),
            "team": ParamSpec(name="team", example="Cardiology-Alpha"),
        },
        data_sources={
            "worklist_0": Relation(
                name="worklist_0",
                rows=[{"patient": "Neil Sorenson", "team": "Cardiology-Alpha"}],
            )
        },
    )

    cleaned, pruned = prune_transient_autoselect_checks(workflow)

    # Exactly the transient auto-selected patient header on search_step was pruned
    assert len(pruned) == 1
    assert pruned[0].step_id == "body_search"
    assert pruned[0].removed_text == "Patient: Neil Sorenson"
    assert pruned[0].superseded_by_step_id == "body_select_row"
    assert pruned[0].target_param == "patient"

    assert cleaned.program is not None
    kept_search_texts = [
        pc.text for pc in cleaned.program.states["s_search"].step.expect
    ]
    assert "Patient: Neil Sorenson" not in kept_search_texts
    # Unrelated team param check and exact empty-result guard MUST survive
    assert "Team: Cardiology-Alpha" in kept_search_texts
    assert "No matching patients found" in kept_search_texts

    # Irreversible Save step MUST keep its confirmation check
    kept_save_texts = [pc.text for pc in cleaned.program.states["s_save"].step.expect]
    assert "Saved Patient: Neil Sorenson" in kept_save_texts
    assert len(hashlib.sha256(pruned[0].removed_text.encode("utf-8")).hexdigest()) == 64
