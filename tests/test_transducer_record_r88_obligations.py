"""The strict verifier reads each fallback label of stacked headings once
(Codex R88).

A write missing under a fallback label stacked many times (``Billing
Currency: EUR | History:``) reads that label's state on each run of shared
parts from the run below it, read once (:attr:`~openadapt.
transducer_obligations._Fold.states`), never down the whole run again, and
one no run shows without going down any.
"""

from __future__ import annotations

from typing import Any

import pytest
from test_transducer_record_r80 import _ratios

from openadapt import transducer_obligations as tob
from openadapt.transducer_obligations import (
    CompiledFieldObligation,
    diff_readback_against_obligations,
)

# -- P2 #11: stacked fallback labels fold in linear time ---------------------

KINDS = ["Billing", "Account", "Order", "Invoice"]


def _stacked(n: int, kinds: int) -> str:
    lines = [f"{KINDS[i % kinds]} Currency: EUR | History:\n" for i in range(n)]
    return "".join(lines) + '  {"ID":"X"}\n{"ID":"A"}'


def _walked(monkeypatch: pytest.MonkeyPatch, n: int, kinds: int) -> int:
    steps = [0]
    real = tob._Fold

    class Counted(real):  # type: ignore[misc, valid-type]
        def __init__(self, parent: Any, labels: dict[str, bool]) -> None:
            steps[0] += 1  # each fold, then each step down a run
            super().__init__(parent, labels)

        @property
        def parent(self) -> Any:
            steps[0] += 1
            return self._parent

        @parent.setter
        def parent(self, value: Any) -> None:
            self._parent = value

    monkeypatch.setattr(tob, "_Fold", Counted)
    try:
        obs = [CompiledFieldObligation("write:c", "write", "Default Currency", "USD")]
        text = _stacked(n, kinds)
        assert not diff_readback_against_obligations(obs, text).all_verified
    finally:
        monkeypatch.undo()
    return steps[0]


@pytest.mark.parametrize("kinds", [1, 4])
def test_r88_stacked_fallback_labels_fold_in_linear_time(
    monkeypatch: pytest.MonkeyPatch, kinds: int
) -> None:
    counts = [_walked(monkeypatch, n, kinds) for n in (32, 64, 128)]
    # Before R88: 528 / 2,080 / 8,256 steps down the run (folds aside), each label read
    # down every run below it again.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert all(c <= (kinds + 1) * n for c, n in zip(counts, (32, 64, 128))), counts


def test_r88_a_fold_reads_each_label_as_before() -> None:
    root = tob._Fold(None, {"a": True})
    mid = tob._Fold(root, {"b": False})
    top = tob._Fold(mid, {"a": False})
    assert [top.state(x) for x in ("a", "b", "c")] == [False, False, None]
    assert [mid.state(x) for x in ("a", "b")] == [True, False]
    assert (root.proved, mid.proved, top.proved) == (1, 1, 0)
    # A branch reads its own run, never its sibling's.
    other = tob._Fold(mid, {"a": True})
    assert other.state("a") is True and top.state("a") is False
    obs = [CompiledFieldObligation("write:c", "write", "Default Currency", "USD")]
    shown = 'Billing Currency: USD\n{"ID":"A"}\n{"ID":"B"}'
    assert diff_readback_against_obligations(obs, shown).all_verified
