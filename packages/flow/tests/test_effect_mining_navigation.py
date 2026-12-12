"""Effect mining keeps read-backs on saves only (#2858).

Compiling without system-of-record snapshots put a learned-search read-back on
every navigation click before the save, and their re-navigation replayed the
Save click with an empty guard. A navigation click gets no read-back, a
re-navigation never passes through a commit control, and the guard lists the
save's label.
"""

from __future__ import annotations

import pytest

from openadapt_flow.compiler import mine_step_effects
from openadapt_flow.compiler.effect_mining import derive_different_path_readback
from openadapt_flow.ir import ActionKind, Step
from tests.test_effect_mining import NOTE, _plain_click, _view_step


def _reopen(step_id: str = "step_003") -> Step:
    return _view_step(
        step_id, action=ActionKind.CLICK, click_point=(70, 65), risk="reversible"
    )


def _save_step() -> Step:
    save = _view_step("step_000", action=ActionKind.CLICK, click_point=(400, 500))
    save.anchor.ocr_text = "Save"
    save.effects = mine_step_effects(
        {"kind": "click"}, save, exclude_texts=(NOTE,)
    ).effects
    return save


def test_a_navigation_click_showing_a_typed_value_gets_no_readback():
    # Opening a chart shows a run input in a stable region; the click saved
    # nothing.
    mined = mine_step_effects(
        {"kind": "click"}, _reopen("step_000"), exclude_texts=(NOTE,)
    )
    assert mined.disposition == "none"
    assert mined.effects == []


def test_the_readback_guard_lists_the_saves_label():
    save = _save_step()
    steps = [
        save,
        _plain_click("step_001", (10, 10)),
        _plain_click("step_002", (20, 10)),
    ]
    assert derive_different_path_readback(steps + [_reopen()]) == 1
    assert save.effects[0].readback.guard.commit_labels == ["Save"]


@pytest.mark.parametrize("risk", ["irreversible", "reversible"])
def test_a_reopen_that_would_click_a_save_is_never_derived(risk):
    # After the save the recording saves again on the way back. Replaying that
    # click would repeat a write, however the click was classified.
    save = _save_step()
    again = _plain_click("step_002", (400, 500))
    again.anchor.ocr_text = "Save"
    again.risk = risk
    steps = [save, _plain_click("step_001", (10, 10)), again, _reopen()]
    assert derive_different_path_readback(steps) == 0
    assert save.effects[0].readback.different_path is False
