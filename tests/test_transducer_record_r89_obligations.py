"""The strict verifier reads each fallback label of headings cycling many
labels in time linear in them (Codex R89).

A write missing under fallback labels stacked many times, each of ``n/2``
labels shown twice (``L000 Currency: EUR | History:`` ... ``L015 Currency:
EUR | History:``, then again), reads each label's state from one table
every run from the same first part shares (:class:`~openadapt.
transducer_obligations._Table`), moved by one part for a run one part
longer, never down the run to the part that last showed that label.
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

# -- P2 #9: fallback labels cycled twice fold in linear time ------------------


def _cycled(n: int) -> str:
    """``n`` fallback labels stacked, ``n/2`` of them each shown twice."""
    lines = [f"L{i % (n // 2):03d} Currency: EUR | History:\n" for i in range(n)]
    return "".join(lines) + '  {"ID":"X"}\n{"ID":"A"}'


def _walked(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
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
        assert not diff_readback_against_obligations(obs, _cycled(n)).all_verified
    finally:
        monkeypatch.undo()
    return steps[0]


def test_r89_cycled_fallback_labels_fold_in_linear_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_walked(monkeypatch, n) for n in (32, 64, 128)]
    # Before R89: 272 / 1,056 / 4,160 folds and steps down the run, each
    # label read down to the part ``n/2`` below that last showed it.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert all(c <= 2 * n for c, n in zip(counts, (32, 64, 128))), counts


def test_r89_a_fold_reads_each_label_across_branches() -> None:
    root = tob._Fold(None, {"a": True})
    left = tob._Fold(root, {"b": False})
    right = tob._Fold(root, {"a": False, "c": True})
    deep = tob._Fold(left, {"a": True})
    # Read in any order, each run reads its own labels, never a sibling's.
    assert [deep.state(x) for x in ("a", "b", "c")] == [True, False, None]
    assert [right.state(x) for x in ("a", "b", "c")] == [False, None, True]
    assert [left.state(x) for x in ("a", "b", "c")] == [True, False, None]
    assert [root.state(x) for x in ("a", "b", "c")] == [True, None, None]
    assert deep.state("a") is True and right.state("a") is False
    assert (root.proved, left.proved, right.proved, deep.proved) == (1, 1, 1, 1)


def test_r89_a_cycled_label_proves_as_before() -> None:
    obs = [CompiledFieldObligation("write:c", "write", "Default Currency", "USD")]
    shown = 'Billing Currency: USD\n{"ID":"A"}\n{"ID":"B"}'
    assert diff_readback_against_obligations(obs, shown).all_verified
    mixed = 'Billing Currency: USD\nBilling Currency: EUR\n{"ID":"A"}\n{"ID":"B"}'
    assert not diff_readback_against_obligations(obs, mixed).all_verified
