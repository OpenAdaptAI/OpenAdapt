"""A flush record below a line heading history inline is a record of its
own, a text history holds whole holds no record, a live record beside any
number of archived rows is the text's, stacked history headings close
together, and long space runs are read once (Codex R93).

``ID: A | Ref: Beta | Mode: Active | History:`` over a flush ``ID: B |
Ref: Beta | Zone: Copper7`` is two records, as :func:`~openadapt.
transducer_fields.current_fields` reads them, never ``B`` archived and both
read as one. ``History:`` then ``  {"ID": "A"}`` leaves no record, one row
as two do. ``ID: A | ... | Zone: Copper7`` over ``History:`` and two
archived rows is the text's one record, as over one. ``Note: x |
History:`` then ``History:`` then ``Details:`` gives no row under
``Details:`` a history heading. ``Note: x | History:`` stacked ``n`` times
holds ``O(n)`` heading references. And a field's line padded with ``n``
spaces is parted in ``O(n)``.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
import test_transducer_record_r92_runtime as r92
from test_transducer_record_r78 import _strict
from test_transducer_record_r80 import _ratios
from test_transducer_record_r84 import OBLIGATIONS
from test_transducer_record_r87 import _all_paths
from test_transducer_record_r92 import (
    BARE_B,
    BOTH_A,
    FLUSH,
    ROW_A,
    ROW_B,
    _read_back,
    _rejects,
    _verifies,
)
from test_transducer_record_r92_runtime import _mode, _restore

from openadapt import transducer_fields as tf
from openadapt import transducer_v3_runtime as rt

NS = (32, 64, 128)

# -- P1 #1: a flush record below an inline history header is its own -------

TWO_LIVE = (
    "ID: A | Ref: Beta | Mode: Active | History:\nID: B | Ref: Beta | Zone: Copper7"
)


def test_r93_a_flush_record_below_an_inline_history_header_is_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Before R93: strict, whole, screen and read back all True and VERIFIED
    # cold, ``ID: B`` archived and ``A``'s Mode and ``B``'s Zone one record.
    _rejects(monkeypatch, tmp_path, TWO_LIVE)
    assert len(tf.current_records(TWO_LIVE)) == 2
    rows, found, _places, _blocks = tf._records(TWO_LIVE)
    assert not tf._archived(TWO_LIVE, rows, found)


def test_r93_a_flush_json_row_below_an_inline_header_stays_archived(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # R92's ``{"ID":"Y"}`` under ``ID: A | ... | History: | Note: archived``.
    _rejects(monkeypatch, tmp_path, FLUSH[0])
    rows, found, _places, _blocks = tf._records(FLUSH[0])
    assert rows.index('{"ID":"Y"}') in tf._archived(FLUSH[0], rows, found)


def test_r93_a_flush_record_below_a_noted_heading_is_live() -> None:
    text = "Note: x | History:\nID: B | Ref: Beta | Zone: Copper7"
    rows, found, _places, _blocks = tf._records(text)
    assert 1 not in tf._archived(text, rows, found)
    # A JSON row there is the header's value: history still.
    text = 'Note: x | History:\n{"ID":"Y"}\nID: B | Ref: Beta'
    rows, found, _places, _blocks = tf._records(text)
    assert 1 in tf._archived(text, rows, found)


# -- P1 #2: a save logged at ``0`` bounds its writes ------------------------


def test_r93_a_save_logged_at_zero_bounds_its_writes() -> None:
    ep = _restore(
        [
            {"field_writes": [_mode("Active", 3)], "executed_seq": 0},
            {"field_writes": [_mode("New", 2)], "executed_seq": 2},
        ]
    )
    # Before R93: ``0`` read as no bound, ``Active`` (3) superseding ``New``.
    assert ep.unknown_write_commits == {1}
    assert [w.value for w in ep.writes] == ["New"]
    # Written at ``0`` in a save at ``0`` it is known.
    ep = _restore([{"field_writes": [_mode("Active", 0)], "executed_seq": 0}])
    assert not ep.unknown_write_commits
    # A save logging no seq (an older writer's) still bounds none.
    ep = _restore([{"field_writes": [_mode("Active", 3)]}])
    assert not ep.unknown_write_commits


def test_r93_a_save_logged_at_zero_never_verifies_a_stale_screen_cold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real = r92._walk

    def walk(obj: Any, fn: Any) -> Any:
        # Commit 1 (Mode ``Active``) logged at ``executed_seq`` ``0``.
        def edit(d: dict[str, Any]) -> dict[str, Any]:
            writes = d.get("field_writes")
            if isinstance(writes, list) and any(
                isinstance(w, dict) and w.get("value") == "Active" for w in writes
            ):
                d = {**d, "executed_seq": 0}
            return fn(d)

        return real(obj, edit)

    monkeypatch.setattr(r92, "_walk", walk)
    # Before R93: ("COMPLETED_UNVERIFIED", "VERIFIED"), ``0`` read as no
    # bound and ``Active`` (3) superseding commit 2's ``New`` (2).
    assert r92._overwritten(tmp_path, r92.STALE, 3) == ("COMPLETED_UNVERIFIED",) * 2


# -- P2 #3: one row history holds whole leaves no record --------------------

ONE_ARCHIVED = 'History:\n  {"ID":"A"}'


@pytest.mark.parametrize(
    "text",
    [ONE_ARCHIVED, 'History:\n{"ID":"A"}', ONE_ARCHIVED + '\n  {"ID":"B"}'],
    ids=["indented", "flush", "two"],
)
def test_r93_a_text_history_holds_whole_holds_no_record(text: str) -> None:
    # Before R93: ``[text]`` and ``[(text,)]`` for one row, none for two.
    assert tf.current_records(text) == []
    assert tf.current_record_parts(text) == []
    assert rt._control_ids([], text, [], "") is None
    assert rt._on_one_record([], text, [], "") is None
    assert _read_back(text) == [False, False]
    assert not any(_all_paths(f"r93-archived-{abs(hash(text))}", text))


def test_r93_a_text_naming_no_record_is_still_read_whole() -> None:
    for text in ("Mode: Active", '{"ID":"A","Mode":"Active"}'):
        assert tf.current_records(text) == [text]
        assert tf.current_record_parts(text) == [(text,)]


# -- P2 #4: a live record beside any number of archived rows ----------------

LIVE = "ID: A | Ref: Beta | Mode: Active | Zone: Copper7\nHistory:\n"


@pytest.mark.parametrize("k", [1, 2, 3])
def test_r93_a_live_record_beside_archived_rows_verifies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, k: int
) -> None:
    text = LIVE + "\n".join(f'  {{"ID":"X{i}"}}' for i in range(k))
    # Before R93: two rows or more left no record: read back [False,
    # False] and COMPLETED_UNVERIFIED cold.
    assert tf.current_record_parts(text) == [(text,)]
    assert tf.current_records(text) == [text]
    _verifies(monkeypatch, tmp_path, text)


# -- P2 #5: stacked flush history headings close together --------------------

STACKED = "Note: x | History:\nHistory:\nDetails:\n"


@pytest.mark.parametrize(
    "rows", [[BOTH_A, BARE_B], [BARE_B, BOTH_A]], ids=["a-first", "b-first"]
)
def test_r93_stacked_history_headings_over_details_hold_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rows: list[str]
) -> None:
    # Before R93: strict False and read back [False, False], ``Note: x |
    # History:`` left over ``Details:``'s rows.
    _verifies(monkeypatch, tmp_path, STACKED + "\n".join(rows))


@pytest.mark.parametrize(
    "rows", [[ROW_A, ROW_B], [ROW_B, ROW_A]], ids=["a-first", "b-first"]
)
def test_r93_stacked_history_headings_never_join_siblings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rows: list[str]
) -> None:
    text = STACKED + "\n".join(rows)
    _rejects(monkeypatch, tmp_path, text)
    heads = tf._headings(text.split("\n"), tf._records(text)[1])[0]
    assert heads[3] == heads[4] == [2]


# -- P2 #6: stacked noted history headings hold linear references ------------


def _stacked(n: int, head: str) -> str:
    return f"{head}\n" * n + '  {"ID":"X"}\n' * n + '{"ID":"A"}\n{"ID":"B"}'


def _references(text: str) -> int:
    rows = text.split("\n")
    return sum(map(len, tf._headings(rows, tf._records(text)[1])[0].values()))


@pytest.mark.parametrize("head", ["History:", "Note: x | History:"])
def test_r93_stacked_history_headings_hold_linear_references(head: str) -> None:
    counts = [_references(_stacked(n, head)) for n in NS]
    # Before R93, ``Note: x | History:``: 1,024 / 4,096 / 16,384.
    assert all(c <= 2 * n for c, n in zip(counts, NS)), counts
    assert all(r <= 2.1 for r in _ratios(counts)), counts
    assert not _strict(_stacked(4, head), OBLIGATIONS)


def test_r93_every_stacked_heading_still_holds_the_first_row() -> None:
    text = _stacked(3, "Note: x | History:")
    heads = tf._headings(text.split("\n"), tf._records(text)[1])[0]
    assert sorted(heads[3]) == [0, 1, 2]
    assert heads[4] == heads[5] == [2]
    assert [r.split("\n")[-1] for r in tf.current_records(text)] == [
        '{"ID":"A"}',
        '{"ID":"B"}',
    ]


# -- P2 #7: long space runs are parted linearly -----------------------------


def _padded(n: int) -> str:
    return "URL: https://example.test/a" + " " * n + "end"


def _ms(n: int) -> float:
    line = _padded(n)
    best = float("inf")
    for _ in range(7):
        start = time.perf_counter()
        tf._field_spans(line)
        best = min(best, time.perf_counter() - start)
    return best * 1000


def test_r93_a_long_space_run_is_parted_linearly() -> None:
    assert tf._field_spans(_padded(8)) == [(0, len(_padded(8)))]
    times = [_ms(n) for n in (512, 1024, 2048)]
    # Before R93: 2.3 / 8.5 / 33.0 ms, the break tried from every space.
    assert all(r <= 3.0 for r in _ratios(times)), times
    assert _ms(4096) < 2.0


def test_r93_spaces_before_a_break_still_part_it() -> None:
    assert tf.split_fields("URL: https://a.test/x" + " " * 40 + "| Note: y") == [
        "URL: https://a.test/x",
        "Note: y",
    ]
    assert tf.uri_spans("  see https://a.test/x") == [(6, 22)]
