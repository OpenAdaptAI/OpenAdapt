"""History named inline never proves a write, a label above a record's row
takes the row as its value, a WAL row, identity or marker not as logged
fails closed, and look-ups, fallback labels, archived rows, indents,
history headings and the one-word evidence match stay linear (Codex R83).

A record a history block holds (:func:`~openadapt.transducer_fields._past`:
``History:`` over it, or ``Note: x | History:`` above it, which no heading
is) is read as the text no record holds alone, never a part of its own. A
label right above a record's row with a line it holds below that row
(``Ref:`` then ``  {"ID": "A"}`` then ``  Beta``) takes the row as its
value, as in the record's whole text. A ``write_records`` row naming a
commit below ``0``, an empty field key or no write restored, an older
identity map holding no ``str`` (``{"id": [null]}``), and a marker at a
place no field names (``["", ""]``) leave every write contradicted. And a
look-up driven by a shared key, fallback labels many records share, a long
note over archived rows, a far indent on a line of siblings, a long
heading's history test and a run of one-letter misses read in time and
memory linear in the text.
"""

from __future__ import annotations

import json
import random
import shutil
import tracemalloc
from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import _claim, _r69_view
from test_transducer_record_r75 import _views
from test_transducer_record_r78 import FINAL, _cold, _rewrite, _run, _strict, _walk
from test_transducer_record_r79 import _two_commits
from test_transducer_record_r80 import CURRENCY, ON_B, _parts_chars, _ratios
from test_transducer_record_r81 import (
    test_r81_shared_parts_read_as_the_whole_record as _reads_as_whole,
)
from test_transducer_record_r82 import FALLBACK, REF_ZONE, _long_heading

from openadapt import _evidence
from openadapt import transducer_fields as tf
from openadapt import transducer_obligations as tob
from openadapt import transducer_v3_runtime as rt

# -- P1 #1: history named inline never proves a write ------------------------

INLINE_HISTORY = (
    'Note: x | History:\n  {"x":{"ID":"X","Ref":"Beta"},"y":{"ID":"Y","Zone":'
    '"Copper7"}}\n{"ID":"A","Ref":"Beta"}\n{"ID":"B","Zone":"Copper7"}'
)


def test_r83_inline_history_never_proves_a_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Before R83: True, ``Note: x | History:`` shared and the row read apart.
    assert not _strict(INLINE_HISTORY, REF_ZONE)
    for parts in tf.json_record_parts(INLINE_HISTORY)[:2]:
        assert all("Ref" not in p for p in parts), parts
    # As each record's whole text reads.
    monkeypatch.setattr(tob, "json_record_parts",
                        lambda t: [(r,) for r in tf.json_records(t)])  # fmt: skip
    assert not _strict(INLINE_HISTORY, REF_ZONE)


@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r83_inline_history_never_reads_back(via: str) -> None:
    text = INLINE_HISTORY.replace('"Ref":"Beta"}', '"Ref":"Beta","Mode":"Active"}', 1)
    assert not _views(f"r83-inline-history-{via}", [text], via)


# -- P1 #2: a label above a record's row takes the row as its value ----------

DETACHED_REF = (
    'Ref:\n  {"ID":"A","Mode":"Active","Zone":"Copper7"}\n  Beta\n  {"ID":"B"}'
)


def _pins_apart(text: str) -> list[bool]:
    shows = rt._pin_check({"ref": "Beta"})
    return [
        shows([rt._current(p) for p in parts[:-1]], rt._current(parts[-1]))
        for parts in tf.current_record_parts(text)
    ]


def test_r83_a_label_takes_the_row_below_it() -> None:
    whole = [rt._shows_pins(t, {"ref": "Beta"}) for t in tf.json_records(DETACHED_REF)]
    assert whole == [False, True]
    # Before R83: [True, True], ``Ref:\n\n  Beta`` shared by A and B.
    assert _pins_apart(DETACHED_REF) == whole
    assert not rt._shows_pins(DETACHED_REF, {"ref": "Beta"})
    assert not _views("r83-detached-ref", [DETACHED_REF], "read_back")


DETACHED_CASES = [
    DETACHED_REF,
    'Ref:\n  {"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}\n  Beta\n'
    '  {"ID":"B","Ref":"Beta"}',
    'Ref:\n  {"ID":"A"}\n  {"ID":"C"}\n  Beta\n  {"ID":"B","Mode":"Active",'
    '"Zone":"Copper7"}',
    'Mode:\n  {"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}\n'
    '  Inactive\n  {"ID":"B","Ref":"Beta"}',
]  # fmt: skip


@pytest.mark.parametrize("text", DETACHED_CASES)
def test_r83_a_detached_label_reads_as_the_whole_record(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    _reads_as_whole(monkeypatch, text)
    whole = [rt._shows_pins(t, {"ref": "Beta"}) for t in tf.current_records(text)]
    assert _pins_apart(text) == whole, text


def test_r83_a_long_heading_still_reads_linearly() -> None:
    counts = [_parts_chars(_long_heading(n)) for n in (64, 128, 256)]
    assert all(r <= 2.3 for r in _ratios(counts)), counts


# -- P1 #3, #4: a row not as logged fails closed ------------------------------


def _rows(edit: Any) -> Any:
    def fix(d: dict[str, Any]) -> dict[str, Any]:
        rows = d.get("write_records")
        if not isinstance(rows, list):
            return d
        return {**d, "write_records": [edit(list(r)) for r in rows]}

    return lambda obj: _walk(obj, fix)


def _at(i: int, value: Any) -> Any:
    def edit(row: list[Any]) -> list[Any]:
        row[i] = value
        return row

    return _rows(edit)


@pytest.mark.parametrize(
    ("at", "value"), [(0, -1), (1, ""), (1, "  "), (0, 7)],
    ids=["negative-commit", "empty-key", "blank-key", "no-such-commit"],
)  # fmt: skip
def test_r83_a_row_naming_no_write_fails_closed(
    tmp_path: Path, at: int, value: Any
) -> None:
    live, cold, _ = _two_commits(
        tmp_path, f"r83-row-{at}-{value!r}", ON_B, "zz-unused", _at(at, value)
    )
    # Before R83: cold VERIFIED, the row kept under no write.
    assert (live, cold) == ("COMPLETED_UNVERIFIED",) * 2, (live, cold)


def test_r83_a_row_locator_names_a_write() -> None:
    assert rt._is_locator([0, "input|mode", "", "", "", []], 6)
    for bad in ([-1, "k", "", "", "", []], [1, "", "", "", "", []],
                [1, " ", "", "", "", []]):  # fmt: skip
        assert not rt._is_locator(bad, 6), bad


def test_r83_a_null_legacy_identity_fails_closed(tmp_path: Path) -> None:
    final = "ID: None | Ref: Beta | Mode: Active | Zone: North7"
    live, cold, _ = _two_commits(
        tmp_path, "r83-null-id", final, "zz-unused", _at(5, {"id": [None]})
    )
    # Before R83: cold VERIFIED on ``ID: None``, ``null`` read as ``"None"``.
    assert (live, cold) == ("COMPLETED_UNVERIFIED",) * 2, (live, cold)


@pytest.mark.parametrize(
    "plain", [{"id": [None]}, {"id": [1]}, {"id": [True]}, {"id": [{}]},
              {"id": [["A"]]}, {"": ["A"]}, {"id": ["A", None]}],
)  # fmt: skip
def test_r83_a_legacy_identity_holds_text(plain: dict[str, Any]) -> None:
    assert not rt._digests_well_formed(plain)
    assert rt._logged_views(plain, "0" * 32) == []
    assert rt._digests_well_formed({"id": ["A"], "ref": ["Beta"]})


# -- P1 #5: a marker at a place no field names fails closed -------------------


@pytest.mark.parametrize(
    "place", [["", ""], ["zone", ""], ["mode", "#nowhere"]],
    ids=["empty", "unnamed-label", "unnamed-place"],
)  # fmt: skip
def test_r83_an_orphaned_marker_fails_closed(tmp_path: Path, place: list[str]) -> None:
    name = f"r83-orphan-{'-'.join(place) or 'empty'}"
    live, task = _run(tmp_path / "wal.jsonl", name)
    _r69_view(live, task, "Ref: Beta\nID: A\nMode: Inactive",
              [("#m", "Mode", "Inactive"), ("#m2", "Mode", "Pending")])  # fmt: skip
    ep = live._v3.ep(live.get_state("r", name))
    pending = rt._echo_digest(ep, "mode", "", "Pending", ep.views)

    def fix(d: dict[str, Any]) -> dict[str, Any]:
        values = d.get("contradicted_values")
        if not isinstance(values, list):
            return d
        return {**d, "contradicted_values": [
            [*place, *m[2:]] if m[2] == pending else m for m in values
        ]}  # fmt: skip

    copy = tmp_path / "copy.jsonl"
    shutil.copy(tmp_path / "wal.jsonl", copy)
    assert pending in copy.read_text()
    _rewrite(copy, lambda obj: _walk(obj, fix))
    assert json.dumps(place)[1:-1].replace(" ", "") in copy.read_text().replace(" ", "")
    cold = _cold(copy)
    for tr in (live, cold):
        _r69_view(tr, task, FINAL)
    claims = [_claim(tr, tr.get_state("r", name)) for tr in (live, cold)]
    # Before R83: cold VERIFIED, ``Pending`` dropped and ``Inactive`` an echo.
    assert claims == ["COMPLETED_UNVERIFIED"] * 2, claims


# -- P2 #6: a look-up leaps over a shared key's places ------------------------


def _leaps(n: int) -> int:
    fs = frozenset
    view = [{"id": fs([f"R{i}"]), "ref": fs(["X"])} for i in range(n)]
    index = rt._Index(view)
    calls = [0]
    real = index._allowed

    def counted(*a: Any) -> Any:
        calls[0] += 1
        return real(*a)

    index._allowed = counted  # type: ignore[method-assign]
    assert all(index.meets_any(c) for c in view)
    return calls[0]


def test_r83_a_shared_key_never_drives_a_look_up() -> None:
    counts = [_leaps(n) for n in (64, 128, 256)]
    # Before R83: 2,144 / 8,384 / 33,152 places merged.
    assert all(c <= 2 * n for c, n in zip(counts, (64, 128, 256))), counts


def test_r83_meets_any_is_meet_on_every_candidate() -> None:
    fs = frozenset
    rng = random.Random(83)
    keys = ["id", "ref", "key", "w.id"]

    def one() -> dict[str, frozenset[str]]:
        return {k: fs(rng.sample("ABC", rng.randint(1, 2))) for k in keys
                if rng.random() < 0.6}  # fmt: skip

    for _ in range(5000):
        view = [one() for _ in range(rng.randint(1, 8))]
        ids = one()
        want = any(rt._meet(ids, c) is not None for c in view)
        assert rt._Index(view).meets_any(ids) is want, (ids, view)


# -- P2 #7: shared fallback labels are folded once ----------------------------


def _label_reads(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    reads = [0]

    class Counted(dict):  # type: ignore[type-arg]
        def items(self) -> Any:
            for kv in super().items():
                reads[0] += 1
                yield kv

    real = tob._write_verdicts

    def counted(*a: Any, **k: Any) -> Any:
        got = real(*a, **k)
        return Counted(got) if isinstance(got, dict) else got

    lines = [f"Currency option{i}: EUR" for i in range(n)]
    lines += [f'{{"ID":"R{i}","Ref":"Beta"}}' for i in range(n)]
    monkeypatch.setattr(tob, "_write_verdicts", counted)
    try:
        assert _strict("\n".join(lines), CURRENCY)
    finally:
        monkeypatch.undo()
    return reads[0]


def test_r83_shared_fallback_labels_are_folded_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_label_reads(monkeypatch, n) for n in (16, 32, 64)]
    # Before R83: 272 / 1,056 / 4,160.
    assert all(c <= 2 * n for c, n in zip(counts, (16, 32, 64))), counts
    # Two labels on two parts still never prove jointly (R82 #5).
    assert not _strict(FALLBACK, CURRENCY)


# -- P2 #8: a long note over archived rows is never copied into each ---------


def _archived(n: int) -> str:
    rows = [f'  {{"ID":"H{i}","Ref":"Beta","Zone":"Copper7"}}' for i in range(n)]
    note = "  Note: " + "x" * (16 * n)
    return "\n".join(["History:", note, *rows, '{"ID":"A"}', '{"ID":"B"}'])


def _json_parts_chars(text: str) -> int:
    seen: dict[int, int] = {}
    for parts in tf.json_record_parts(text):
        seen.update((id(p), len(p)) for p in parts)
    return sum(seen.values())


def test_r83_archived_rows_never_copy_their_note() -> None:
    counts = [_json_parts_chars(_archived(n)) for n in (64, 128, 256)]
    # Before R83: 1,057,701 chars at 256 for 8,633 of text.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert counts[-1] <= 2 * len(_archived(256)), counts
    assert not _strict(_archived(4), REF_ZONE)


# -- P2 #9: a far indent on a line of siblings is never copied ---------------


def _far(n: int) -> str:
    env = {f"r{i}": {"ID": f"R{i}", "Mode": "Active"} for i in range(n)}
    return " " * (16 * n) + json.dumps(env)


def test_r83_a_far_indent_is_never_copied_into_each_sibling() -> None:
    counts = [_parts_chars(_far(n)) for n in (64, 128, 256)]
    # Before R83: 1,058,852 chars at 256 for 14,372 of text.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert counts[-1] <= 2 * len(_far(256)), counts
    assert tf._kept_lead(" " * 99 + "{}", 4) == " " * 4
    assert tf._kept_lead("\t{}", 10) == "\t" and tf._kept_lead("  {}", -2) == ""


# -- P2 #10: a long heading is tested for history once ------------------------


def _history_chars(monkeypatch: pytest.MonkeyPatch, text: str) -> int:
    total = [0]
    real = tf._history_heading

    def counted(line: str, *a: Any, **k: Any) -> bool:
        total[0] += len(line)
        return real(line, *a, **k)

    monkeypatch.setattr(tf, "_history_heading", counted)
    try:
        assert rt._shows_pins(text, {"ref": "Beta"})
    finally:
        monkeypatch.undo()
    return total[0]


def test_r83_a_long_heading_is_tested_for_history_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_history_chars(monkeypatch, _long_heading(n)) for n in (32, 64, 128)]
    # Before R83: 18,981 / 70,725 / 272,517.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert counts[-1] <= 4 * len(_long_heading(128)), counts


# -- P2 #11: one-word misses are dropped as they are found -------------------


def test_r83_one_word_misses_are_never_kept() -> None:
    from openadapt_types import evidence as shared

    text = "a" * 200_000
    for spans in (_evidence._spans, shared._spans):
        tracemalloc.start()
        try:
            assert spans("a", text) == []
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        # Before R83: 8,217,153 bytes, every raw place kept in a list.
        assert peak < 1_000_000, peak
    assert _evidence._spans("a", "a aa a") == [(0, 1), (5, 6)]
    assert list(_evidence._matches([1, 1], [1, 1, 1, 2, 1, 1])) == [0, 1, 4]
