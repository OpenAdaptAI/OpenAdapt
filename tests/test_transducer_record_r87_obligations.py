"""The strict verifier keeps stacked headings' folds and a row's field
masks linear (Codex R87).

A missing write over history headings stacked many times keys each fold
of the parts records share by the fold before it and one part more, never
by every part of the run again. And a row of many fields the matcher
blanks is built once, never again for each field on it.
"""

from __future__ import annotations

from typing import Any

import pytest
from test_transducer_record_r80 import _ratios

from openadapt import transducer_fields as tf
from openadapt import transducer_obligations as tob
from openadapt.transducer_obligations import (
    CompiledFieldObligation,
    diff_readback_against_obligations,
)

# -- P2 #10: stacked headings keep the verifier's folds linear ---------------


def _stacked(n: int) -> str:
    return ("History:\n" * n) + '  {"ID":"X"}\n{"ID":"A"}'


def _fold_keys(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    folds: list[Any] = []
    real = tob._Fold

    class Counted(real):  # type: ignore[misc, valid-type]
        def __init__(self, parent: Any, labels: dict[str, bool]) -> None:
            super().__init__(parent, labels)
            folds.append(self)

    monkeypatch.setattr(tob, "_Fold", Counted)
    try:
        obs = [CompiledFieldObligation("write:mode", "write", "Mode", "Active")]
        assert not diff_readback_against_obligations(obs, _stacked(n)).all_verified
    finally:
        monkeypatch.undo()
    # Each fold is keyed under the fold before it (or, first, under its
    # obligation) by its one part more.
    return sum(len(f.after) for f in folds) + sum(f.parent is None for f in folds)


def test_r87_stacked_headings_fold_in_linear_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_fold_keys(monkeypatch, n) for n in (32, 64, 128)]
    # Before R87: 560 / 2,144 / 8,384 key elements, each fold keyed by
    # every part of its run.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert all(c <= 2 * n for c, n in zip(counts, (32, 64, 128))), counts


def test_r87_a_fold_reads_as_before() -> None:
    obs = [
        CompiledFieldObligation("record", "record_identity", "Ref", "Beta"),
        CompiledFieldObligation("write:mode", "write", "Mode", "Active"),
    ]
    shared = 'Ref: Beta\nMode: Active\n{"ID":"A"}\n{"ID":"B"}'
    assert diff_readback_against_obligations(obs, shared).all_verified
    other = 'Ref: Beta\nMode: Active\n{"ID":"A","Mode":"Off"}\n{"ID":"B","Mode":"Off"}'
    assert not diff_readback_against_obligations(obs, other).all_verified


# -- P2 #11B: a row of many fields is masked once ----------------------------


def _row(n: int) -> str:
    return " | ".join(["Mode: Active"] * n)


def _built(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    chars = [0]
    real = tob._blanked

    def counted(line: str, spans: Any) -> str:
        out = real(line, spans)
        chars[0] += len(out)
        return out

    monkeypatch.setattr(tob, "_blanked", counted)
    try:
        masked = tob.field_values_only(_row(n))
    finally:
        monkeypatch.undo()
    assert masked.count(tf.FIELD_BARRIER) == n
    assert masked.count("Active") == n
    return chars[0]


def test_r87_a_row_of_many_fields_is_masked_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_built(monkeypatch, n) for n in (32, 64, 128)]
    # Before R87: 15,264 / 61,248 / 245,376 characters, the row rebuilt
    # for each field on it.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert all(c <= len(_row(n)) for c, n in zip(counts, (32, 64, 128))), counts


def test_r87_masks_read_as_before() -> None:
    assert tob._blanked("ab cd", [(0, 2), (3, 5)]) == "\x00  \x00 "
    assert tob._blanked("ab", []) == "ab"
    assert tob._blank("Mode: x", 0, 7) == "\x00      "
    assert tob._blank("ab", 1, 1) == "ab"
    masked = tob.field_values_only("Mode: Active | Zone: Copper7")
    assert masked == "\x00     Active | \x00     Copper7"
