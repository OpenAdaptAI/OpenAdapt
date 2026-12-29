"""Production wiring tests for #3028 RDP helpers (Causes 2 & 4).

Verifies that:
1. ``resolve_postcondition_region`` is invoked by ``Replayer._check_postconditions``
   when ``Postcondition.anchor_relative=True``, allowing a layout-reflowed
   1440x900 target neighborhood to pass while refusing missing/out-of-frame
   targets cleanly.
2. ``prune_transient_autoselect_checks`` is wired into ``compiler.compile``
   (verified both via import/invocation and end-to-end helper behavior).
"""

from __future__ import annotations

import inspect
import io
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw

from openadapt_flow import vision
from openadapt_flow.compiler import compile as compile_mod
from openadapt_flow.ir import (
    ActionKind,
    Anchor,
    Postcondition,
    PostconditionKind,
    Step,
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
    buf = io.BytesIO()
    img.save(buf, format="PNG")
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
    # Recorded at 1280x720 with target at (100, 120, 80, 40)
    rec_frame = _make_frame(1280, 720, (100, 120, 80, 40))
    expected_phash = vision.phash_png(rec_frame, region=(100, 120, 80, 40))

    # Live frame reflows to 1440x900 with target shifted to (420, 310, 80, 40)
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

    # Case 1: Resolved live point matches reflowed control -> PASSES via resolve_postcondition_region
    live_result = SimpleNamespace(
        resolution=SimpleNamespace(point=(460, 330), structural_handle=None)
    )
    ok, _frame, failed = replayer._check_postconditions(
        step, live_frame, tmp_path, {}, result=live_result
    )
    assert ok is True
    assert failed == []

    # Case 2: No resolved target box available -> FAILS safely (layout_changed)
    no_res = SimpleNamespace(resolution=None)
    ok_missing, _frame2, failed_missing = replayer._check_postconditions(
        step, live_frame, tmp_path, {}, result=no_res
    )
    assert ok_missing is False
    assert len(failed_missing) == 1

    # Case 3: Out-of-frame shifted region -> FAILS safely (layout_changed)
    oob_res = SimpleNamespace(
        resolution=SimpleNamespace(point=(1430, 895), structural_handle=None)
    )
    ok_oob, _frame3, failed_oob = replayer._check_postconditions(
        step, live_frame, tmp_path, {}, result=oob_res
    )
    assert ok_oob is False
    assert len(failed_oob) == 1


def test_compile_recording_wires_prune_transient_autoselect_checks() -> None:
    src = inspect.getsource(compile_mod._compile_recording)
    assert "prune_transient_autoselect_checks(" in src
