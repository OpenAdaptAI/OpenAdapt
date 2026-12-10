"""A form's place compares without the space around it, a history header
before a row's label keeps the row history, the fields before an inline
history header are every record's, a header stacked over a swept heading
takes no line after it, no reader mark is ever a value, and label lines,
stacked headings and field masks stay linear (Codex R86).

A write saved in ``" #form "`` and a field reopened there are in one place
live and after a restart, whatever spelling the screen or the WAL kept.
``History: | Ref:`` over ``  Beta | ID: A`` reads ``Beta`` as history
apart as whole. ``Previous Balance: 5 | History:`` gives ``Previous
Balance: 5`` to the records below the block too. ``Note: x | History:``
over ``Audit log:`` and its block is left ``Note: x``, never taking the
record after them as its value. A pin, identity or write holding
:data:`~openadapt.transducer_fields.FIELD_BARRIER` or
:data:`~openadapt.transducer_fields.URI_MASK` is shown nowhere. And a long
label line is cut once, stacked history headings are kept once each, and
a field mask never copies the lines after each one.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import _Agent, _claim, _input, _r69_view, _screen, _task
from test_transducer_record_r75 import FIELDS, MODE_ZONE, _views
from test_transducer_record_r78 import FINAL, _cold, _rewrite, _strict, _walk
from test_transducer_record_r80 import _ratios
from test_transducer_record_r81 import (
    test_r81_shared_parts_read_as_the_whole_record as _reads_as_whole,
)
from test_transducer_record_r83 import _json_parts_chars, _pins_apart
from test_transducer_record_r84 import OBLIGATIONS, _read_back_on
from test_transducer_record_r85 import BEFORE_HISTORY, PLAIN_ROW

from openadapt import transducer_fields as tf
from openadapt import transducer_obligations as tob
from openadapt import transducer_v3_runtime as rt
from openadapt.simplex_transducer import SimplexTransducer, WriteAheadSagaLog
from openadapt.transducer_fresh_view import evaluate_reopened_record
from openadapt.transducer_obligations import (
    CompiledFieldObligation,
    diff_readback_against_obligations,
)

# -- P1 #1: a form's place compares without the space around it --------------


def _contradicted_in(
    tmp_path: Path, name: str, form: str
) -> tuple[SimplexTransducer, dict[str, Any]]:
    """Mode and Zone saved in ``form``, then ``Mode: Inactive`` shown beside
    Mode controls in ``form`` showing ``Inactive`` and ``Pending``."""
    plan = {"fields": [{"selector": f[0], "name": f[1], "value": f[2]} for f in FIELDS],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    commit = {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}
    live = SimplexTransducer(
        _Agent([commit] + [{"type": "click"}] * 6),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(tmp_path / "wal.jsonl"),
    )
    task = {**_task(name), "instruction": MODE_ZONE}
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    inputs = [_input(f[0], f[1], "", form=form) for f in FIELDS]
    live.act(_screen(*inputs, save, text="Ref: Beta"), task)
    _r69_view(live, task, "Ref: Beta\nID: A\nMode: Inactive",
              [("#m", "Mode", "Inactive", form),
               ("#m2", "Mode", "Pending", form)])  # fmt: skip
    return live, task


def _padded(d: dict[str, Any]) -> dict[str, Any]:
    places = d.get("contradicted_fields")
    if not isinstance(places, list):
        return d
    return {**d, "contradicted_fields": [[m[0], f" {m[1].strip()} "] for m in places]}


@pytest.mark.parametrize("form", [" #form ", "#form"])
@pytest.mark.parametrize("edit", [None, _padded], ids=["as-logged", "padded"])
def test_r86_a_padded_form_is_one_place_live_and_cold(
    tmp_path: Path, form: str, edit: Any
) -> None:
    name = f"r86-form-{form.strip()}-{len(form)}-{edit is None}"
    live, task = _contradicted_in(tmp_path, name, form)
    copy = tmp_path / "copy.jsonl"
    shutil.copy(tmp_path / "wal.jsonl", copy)
    if edit is not None:
        _rewrite(copy, lambda obj: _walk(obj, edit))
        assert '" #form "' in copy.read_text()
    cold = _cold(copy)
    for tr in (live, cold):
        _r69_view(tr, task, FINAL)
    claims = [_claim(tr, tr.get_state("r", name)) for tr in (live, cold)]
    # Before R86: cold VERIFIED for ``" #form "``, the write restored in
    # ``" #form "`` and the reopened field in ``#form``.
    assert claims == ["COMPLETED_UNVERIFIED"] * 2, claims


def test_r86_a_form_compares_without_space() -> None:
    assert rt._container_of({"form": " #form "}) == "#form"
    assert rt._container_of({"form": " ", "container": "#a"}) == "#a"
    assert rt._container_of({"frame": "  "}) == ""


# -- P1 #2: a history header before a row's label keeps the row history -----

HISTORY_REF = PLAIN_ROW.replace("Note: x | Ref:", "History: | Ref:")
HISTORY_HEADS = [
    "History: | Ref:",
    "Note: x | History: | Ref:",
    "Previous Balance: | Ref:",
    "History: | Note: x | Ref:",
]


@pytest.mark.parametrize("head", HISTORY_HEADS)
def test_r86_a_history_header_before_a_label_keeps_the_row_history(
    monkeypatch: pytest.MonkeyPatch, head: str
) -> None:
    text = PLAIN_ROW.replace("Note: x | Ref:", head)
    # The line read as cut at its history header (``History:``) heads the
    # row below it: the row is history, as under ``History:`` alone, no
    # record now, so one current record is left (``B``) and reading apart
    # is reading whole; a JSON row there is an archived record of its own
    # (:func:`test_r86_a_json_row_under_such_a_line_is_history`).
    assert tf._heads_history_cut(head)
    assert "ID: A" not in tf.current_fields(text)
    assert tf.current_records(text) == [text]
    assert tf.json_record_parts(text) == [(text,)]
    whole = [rt._shows_pins(t, {"ref": "Beta"}) for t in tf.current_records(text)]
    assert _pins_apart(text) == whole
    # Before R86: True, ``Ref:`` cut from ``History:`` and bound to ``Beta``
    # on A, read apart as current.
    assert not _strict(text, OBLIGATIONS)
    assert not _views(f"r86-history-ref-{len(head)}", [text], "read_back")
    _reads_as_whole(monkeypatch, text)


@pytest.mark.parametrize("head", HISTORY_HEADS[:2])
def test_r86_a_json_row_under_such_a_line_is_history(head: str) -> None:
    text = f'{head}\n  {FINAL}\n{{"ID":"B","Ref":"Beta"}}'
    rows, found, _places, blocks = tf._records(text)
    assert tf._past(text, rows, found, blocks) == {1}
    assert not _strict(text, OBLIGATIONS)


def test_r86_a_label_with_no_history_before_still_binds() -> None:
    for head in ("Note: x | Ref:", "History: Old | Ref:"):
        assert not tf._heads_history_cut(head)
        text = PLAIN_ROW.replace("Note: x | Ref:", head)
        assert _pins_apart(text) == [True, True], head
    assert _strict(PLAIN_ROW, OBLIGATIONS)


# -- P2 #3: the fields before an inline history header are every record's ---

LIVE_BELOW = BEFORE_HISTORY.replace('{"ID":"B"}', '{"ID":"B","Mode":"Active"}')
PREVIOUS_MODE = [
    ("record", "record_identity", "Ref", "Beta"),
    ("write:previous", "write", "Previous Balance", "5"),
    ("write:mode", "write", "Mode", "Active"),
]


def test_r86_fields_before_inline_history_are_every_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Before R86: False, ``Previous Balance: 5`` the archived row's alone.
    assert _strict(LIVE_BELOW, PREVIOUS_MODE)
    assert _strict(LIVE_BELOW.replace(' | History:\n  {"ID":"X"}', ""), PREVIOUS_MODE)
    assert not _strict(LIVE_BELOW.replace(": 5", ": 6"), PREVIOUS_MODE)
    assert not _strict(
        LIVE_BELOW.replace('"Mode":"Active"', '"Mode":"Off"'), PREVIOUS_MODE
    )
    _reads_as_whole(monkeypatch, LIVE_BELOW)
    # The rows the header holds stay history.
    rows, found, _places, blocks = tf._records(LIVE_BELOW)
    assert tf._past(LIVE_BELOW, rows, found, blocks) == {1}


def test_r86_a_valueless_label_before_inline_history_takes_nothing() -> None:
    text = 'Note: | History:\n  {"ID":"X"}\nRef: Beta\n{"ID":"B","Mode":"Active"}'
    assert all("Note:" not in parts[0] for parts in tf.json_record_parts(text))


# -- P2 #4: a header stacked over a swept heading takes no line after it -----

STACKED = "Note: x | History:\nAudit log:\n  ID: Old\n" + FINAL


def test_r86_a_stacked_inline_header_takes_no_record_after_it() -> None:
    # Before R86: False, ``History:`` left to take ``FINAL`` as its value.
    assert _strict(STACKED, OBLIGATIONS)
    now = tf.current_fields(STACKED)
    assert now.split("\n") == ["Note: x", "", "", FINAL], now
    assert tf.current_fields(now) == now
    # A history row in the block stays history.
    old = STACKED.replace("ID: Old", "Mode: Inactive")
    assert "Inactive" not in tf.without_history_fields(tf.current_fields(old))


@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r86_a_stacked_inline_header_reads_back(via: str) -> None:
    assert _views(f"r86-stacked-{via}", [STACKED], via)


# -- P2 #5, #6: no reader mark is ever a value --------------------------------


def test_r86_a_field_barrier_is_no_identity() -> None:
    obs = [
        CompiledFieldObligation("record", "record_identity", "Ref", "\x00"),
        CompiledFieldObligation("write:mode", "write", "Mode", "Active"),
    ]
    # Before R86: True, ``Mode:`` blanked to the barrier read as ``Ref``.
    assert not diff_readback_against_obligations(obs, "Mode: Active").all_verified


@pytest.mark.parametrize("mark", [tf.FIELD_BARRIER, tf.URI_MASK, "\x02"])
def test_r86_no_reader_mark_is_a_pin_or_write(mark: str) -> None:
    text = "Link: urn:x:A\nMode: Active\nZone: Copper7"
    # Before R86: [True, True] for ``\x01``, the mask over ``urn:x:A``.
    assert _read_back_on(mark, text) == [False, False]
    assert not rt._pins_in("Link: urn:x:A", {"ref": mark})[0]
    write = rt.SavedWrite("notes", mark * 6, 1)
    # Before R86: True for ``\x01``, six of the seven mask characters.
    assert not rt._verbatim_in(write, "Ref: Beta\nLink: urn:x:A")
    obs = [CompiledFieldObligation("write:mode", "write", "Mode", "Active")]
    # Before R86: verified for ``\x01``.
    assert not evaluate_reopened_record(obs, text, ["Active"], {"ref": mark}).ok
    assert not _strict("Ref: Beta\nLink: urn:x:A", [
        ("record", "record_identity", "Ref", "Beta"),
        ("write:notes", "write", "Notes", mark * 7),
    ])  # fmt: skip


def test_r86_a_value_with_no_reader_mark_still_shows() -> None:
    obs = [CompiledFieldObligation("write:mode", "write", "Mode", "Active")]
    assert evaluate_reopened_record(
        obs, "Ref: Beta\nMode: Active", ["Active"], {"ref": "Beta"}
    ).ok
    assert _read_back_on("Beta", "Ref: Beta\nMode: Active\nZone: Copper7") == [True] * 2
    assert tf.holds_reader_mark("a\x01") and not tf.holds_reader_mark("urn:x:A")


# -- P2 #7: a long label line is cut once ------------------------------------


def _cut_chars(monkeypatch: pytest.MonkeyPatch, text: str) -> int:
    chars = [0]
    real = tf._label_cut

    def counted(line: str) -> tuple[int, int]:
        chars[0] += len(line)
        return real(line)

    monkeypatch.setattr(tf, "_label_cut", counted)
    try:
        tf.json_record_parts(text)
    finally:
        monkeypatch.undo()
    return chars[0]


def _siblings(n: int) -> str:
    rows = [f"  Beta | ID: {i}" for i in range(n)]
    return "\n".join(["Note: " + "x" * (16 * n) + " | Ref:", *rows])


def _subheaded(n: int) -> str:
    lines = ["Note: " + "x" * (16 * n) + " | History:"]
    for i in range(n):
        lines += [f"  Section{i}:", f'    {{"ID":"H{i}","Ref":"Beta"}}']
    return "\n".join([*lines, '{"ID":"A"}', '{"ID":"B"}'])


@pytest.mark.parametrize("make", [_siblings, _subheaded], ids=["siblings", "archived"])
def test_r86_a_long_label_line_is_cut_once(
    monkeypatch: pytest.MonkeyPatch, make: Any
) -> None:
    counts = [_cut_chars(monkeypatch, make(n)) for n in (32, 64, 128)]
    # Before R86: 17,325 / 67,405 (siblings), 16,928 / 66,624 (archived) at
    # 32 and 64.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert counts[-1] <= 2 * len(make(128)), counts
    assert not _strict(_subheaded(4), OBLIGATIONS)


# -- P2 #8: stacked history headings are kept once each ----------------------


def _stacked(n: int) -> str:
    return ("History:\n" * n) + '  {"ID":"X"}\n{"ID":"A"}'


def test_r86_stacked_history_headings_are_kept_once() -> None:
    counts = [_json_parts_chars(_stacked(n)) for n in (32, 64, 128)]
    # Before R86: 4,730 / 18,666 chars at 32 and 64, for 311 and 599 of text.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert all(c <= len(_stacked(n)) for c, n in zip(counts, (32, 64, 128))), counts
    archived = ("History:\n" * 8) + "  " + FINAL + '\n{"ID":"B"}'
    assert not _strict(archived, OBLIGATIONS)
    rows, found, _places, blocks = tf._records(archived)
    assert tf._past(archived, rows, found, blocks) == {8}


# -- P2 #9: a field mask never copies the lines after each one ---------------


class _Rows(list):  # type: ignore[type-arg]
    copied = 0

    def __getitem__(self, k: Any) -> Any:
        got = super().__getitem__(k)
        if isinstance(k, slice):
            _Rows.copied += len(got)
        return got


def _mask_copies(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    real = tob.split_lines
    monkeypatch.setattr(tob, "split_lines", lambda t: _Rows(real(t)))
    _Rows.copied = 0
    try:
        text = "\n".join(["Mode: Active"] * n)
        masked = tob.field_values_only(text)
        assert masked.split("\n") == [tf.FIELD_BARRIER + "     Active"] * n
    finally:
        monkeypatch.undo()
    return _Rows.copied


def test_r86_a_field_mask_copies_no_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    # Before R86: 2,016 / 8,128 / 32,640 rows copied.
    assert [_mask_copies(monkeypatch, n) for n in (64, 128, 256)] == [0, 0, 0]
    # A label with no value still takes the next non-empty line's, across
    # blank lines, laid out alone on its line too.
    taken = tob._unlabeled("Note:\n\n  Alpha\nRef: B", lambda _l, v: v == "Alpha")
    assert taken == "\x00    \n\n\x00      \nRef: B"
    assert tob._unlabeled("Note:\n\n  Alpha", lambda _l, v: v == "Beta") == (
        "Note:\n\n  Alpha"
    )
    alone = tob._unlabeled("Note\n\nAlpha", lambda _l, v: v == "Alpha", layouts=True)
    assert alone == "\x00   \n\n\x00    "


def test_r86_a_runtime_field_read_copies_no_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Any] = []
    real = rt._part_entries

    def spy(part: str, want: str, rest: str, below: Any, *a: Any) -> Any:
        seen.append(below)
        return real(part, want, rest, below, *a)

    monkeypatch.setattr(rt, "_part_entries", spy)
    text = "\n".join(["Mode: Active"] * 64 + ["Zone:", "", "Copper7"])
    assert rt._field_values(text, "Zone") == ["copper7"]
    assert rt._field_values("Mode:\nActive", "Mode") == ["active"]
    # Every field reads the one list of lines by place, never a copy of
    # the lines after it.
    rows = {id(b[0]) for b in seen if len(b[0]) > 2}
    assert len(rows) == 1 and all(isinstance(b[1], int) for b in seen), seen[:2]
