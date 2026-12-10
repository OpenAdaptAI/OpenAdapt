"""A label shown with no value is read as Unicode reads space, a line every
record shares takes the row below it as its value, a candidate or locator
not as logged fails closed, no stand-in is a value a pin may ask for, a
history field asked for is read on its archived row, and look-ups,
fallback folds, deep indents and long headings stay linear (Codex R84).

``History:\\u00a0`` heads history as ``History:`` does, a space no letter
is. ``Note: x | Ref:`` right above a record's row takes the row as its
value, as a heading alone does (R83). A legacy candidate keyed by ``""``
or ``" "`` and a locator naming no label once read as labels compare
(``[" ", ""]``) leave every write contradicted, never dropped. What stands
for a row in a shared part is a JSON object no pin or write may ask for,
never ``{}``. A record a history heading holds keeps that heading and what
it holds as one part all such rows share, so ``Previous Balance:`` then
``  5`` is read as in the whole text. A look-up reads each query value
once, a fallback fold reads each shared part's labels once, a deep heading
indent is never copied into each sibling, and a long heading is tested once.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import (
    _Agent,
    _claim,
    _input,
    _r69_view,
    _screen,
    _task,
)
from test_transducer_record_r75 import _views
from test_transducer_record_r78 import FINAL, _cold, _rewrite, _run, _strict, _walk
from test_transducer_record_r79 import _two_commits
from test_transducer_record_r80 import CURRENCY, ON_B, _parts_chars, _ratios
from test_transducer_record_r81 import (
    test_r81_shared_parts_read_as_the_whole_record as _reads_as_whole,
)
from test_transducer_record_r82 import REF_ZONE, _long_heading
from test_transducer_record_r83 import (
    INLINE_HISTORY,
    _archived,
    _at,
    _json_parts_chars,
    _pins_apart,
)

from openadapt import transducer_fields as tf
from openadapt import transducer_obligations as tob
from openadapt import transducer_v3_runtime as rt
from openadapt.simplex_transducer import SimplexTransducer

OBLIGATIONS = [
    ("record", "record_identity", "Ref", "Beta"),
    ("write:mode", "write", "Mode", "Active"),
    ("write:zone", "write", "Zone", "Copper7"),
]

# -- P1 #1: a no-break space is no value --------------------------------------

NBSP_HISTORY = (
    'Note: x | History: \n  {"ID":"X","Ref":"Beta","Mode":"Active",'
    '"Zone":"Copper7"}\n{"ID":"A","Ref":"Beta"}'
)


@pytest.mark.parametrize("space", [" ", " ", "　", ""])
def test_r84_a_unicode_space_after_history_is_no_value(space: str) -> None:
    text = NBSP_HISTORY.replace(" ", space)
    # Before R84: True for `` ``, the space read as the header's value.
    assert not _strict(text, OBLIGATIONS), repr(space)
    assert tf._history_heading("History:" + space)
    assert tf.history_header("History:" + space)


@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r84_a_unicode_space_after_history_never_reads_back(via: str) -> None:
    assert not _views(f"r84-nbsp-{via}", [NBSP_HISTORY], via)


# -- P1 #2: a shared line's label takes the row below it ---------------------

INLINE_REF = 'Note: x | Ref:\n  {"ID":"A","Mode":"Active","Zone":"Copper7"}\n  Beta\n  {"ID":"B"}'  # fmt: skip


def test_r84_a_shared_label_takes_the_row_below_it() -> None:
    whole = [rt._shows_pins(t, {"ref": "Beta"}) for t in tf.json_records(INLINE_REF)]
    assert whole == [False, True]
    # Before R84: [True, True], ``Note: x | Ref:`` shared and A left out.
    assert _pins_apart(INLINE_REF) == whole
    assert not _views("r84-inline-ref", [INLINE_REF], "read_back")


INLINE_CASES = [
    INLINE_REF,
    'Note: x | Ref:\n  {"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}\n'
    '  Beta\n  {"ID":"B","Ref":"Beta"}',
    'Note: x | Mode:\n  {"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}\n'
    '  Inactive\n  {"ID":"B","Ref":"Beta"}',
    'Ref: Beta | Mode:\n{"ID":"A","Mode":"Active","Zone":"Copper7"}\nInactive\n'
    '{"ID":"B"}',
]  # fmt: skip


@pytest.mark.parametrize("text", INLINE_CASES)
def test_r84_a_shared_label_reads_as_the_whole_record(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    _reads_as_whole(monkeypatch, text)
    whole = [rt._shows_pins(t, {"ref": "Beta"}) for t in tf.current_records(text)]
    assert _pins_apart(text) == whole, text


def test_r84_a_shared_label_takes_the_line_below_without_a_row_between() -> None:
    text = 'Note: x | Ref:\n  Beta\n{"ID":"A","Mode":"Active"}\n{"ID":"B"}'
    assert _pins_apart(text) == [True, True]
    assert tf._takes_next("Note: x | Ref:") and tf._takes_next("Ref:")
    assert not tf._takes_next("Note: x | Ref: Beta")
    assert not tf._takes_next('Ref: ""') and not tf._takes_next('{"Ref": ""}')


def _gaps(n: int) -> str:
    return "\n".join(f'Note: x | Ref{i}:\n  {{"ID":"R{i}"}}\n  v{i}' for i in range(n))


def test_r84_a_label_over_each_row_is_read_linearly() -> None:
    counts = [_parts_chars(_gaps(n)) for n in (32, 64, 128)]
    # A part copied for each label: 24,854 / 98,870 / 401,554 chars.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert counts[-1] <= 2 * len(_gaps(128)), counts


# -- P1 #3: a legacy candidate keyed by nothing fails closed -----------------


@pytest.mark.parametrize("key", ["", " ", " "])
def test_r84_a_legacy_candidate_keyed_by_nothing_fails_closed(
    tmp_path: Path, key: str
) -> None:
    payload = [{key: ["ab" * 32]}]
    live, cold, _ = _two_commits(
        tmp_path, f"r84-key-{key!r}", ON_B, "zz-unused", _at(5, payload)
    )
    # Before R84: cold VERIFIED, the candidate dropped and the record lost.
    assert (live, cold) == ("COMPLETED_UNVERIFIED",) * 2, (live, cold)


def test_r84_a_candidate_list_is_read_whole_or_not_at_all() -> None:
    good = {"ab" * 32: ["cd" * 32]}
    assert rt._digests_well_formed([good])
    for bad in ([{"": ["ab" * 32]}], [{" ": ["ab" * 32]}], [good, {"": ["ab" * 32]}]):
        assert not rt._digests_well_formed(bad), bad
        assert rt._logged_views(bad, "0" * 32) == [], bad
    assert rt._logged_views([[good, {"": ["ab" * 32]}]], "0" * 32) == []
    assert rt._logged_views([[good], ["no candidate"]], "0" * 32) == []
    assert len(rt._logged_views([[good]], "0" * 32)) == 1


# -- P1 #4: a locator naming nothing once read so fails closed ---------------


@pytest.mark.parametrize(
    "place", [[" ", ""], [" ", " "], ["_", ""]],
    ids=["space", "nbsp", "underscore"],
)  # fmt: skip
def test_r84_a_blank_locator_fails_closed(tmp_path: Path, place: list[str]) -> None:
    name = f"r84-blank-{place[0].encode().hex()}"
    live, task = _run(tmp_path / "wal.jsonl", name)
    _r69_view(live, task, "Ref: Beta\nID: A\nMode: Inactive",
              [("#m", "Mode", "Inactive"), ("#m2", "Mode", "Pending")])  # fmt: skip
    ep = live._v3.ep(live.get_state("r", name))
    pending = rt._echo_digest(ep, "mode", "", "Pending", ep.views)

    def fix(d: dict[str, Any]) -> dict[str, Any]:
        values = d.get("contradicted_values")
        if not isinstance(values, list):
            return d
        return {
            **d,
            "contradicted_values": [
                [*place, *m[2:]] if m[2] == pending else m for m in values
            ],
            "contradicted_fields": [*d.get("contradicted_fields", []), place],
        }

    copy = tmp_path / "copy.jsonl"
    shutil.copy(tmp_path / "wal.jsonl", copy)
    _rewrite(copy, lambda obj: _walk(obj, fix))
    assert json.dumps(place)[1:-1] in copy.read_text()
    cold = _cold(copy)
    for tr in (live, cold):
        _r69_view(tr, task, FINAL)
    claims = [_claim(tr, tr.get_state("r", name)) for tr in (live, cold)]
    # Before R84: cold VERIFIED, ``[" ", ""]`` read as ``("", "")`` once kept.
    assert claims == ["COMPLETED_UNVERIFIED"] * 2, claims


def test_r84_a_locator_keeps_its_digest_as_labels_compare(tmp_path: Path) -> None:
    name = "r84-cased"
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
            ["Mode", *m[1:]] if m[2] == pending else m for m in values
        ]}  # fmt: skip

    copy = tmp_path / "copy.jsonl"
    shutil.copy(tmp_path / "wal.jsonl", copy)
    _rewrite(copy, lambda obj: _walk(obj, fix))
    assert '"Mode"' in copy.read_text()
    cold = _cold(copy)
    state = cold.get_state("r", name)
    cold._v3.off_record_commits(state)  # restores what the WAL logged
    restored = cold._v3.ep(state).reopened_fields
    # ``Mode`` and ``mode`` are one label: the digest kept, never dropped.
    assert pending in [getattr(f[2], "digest", None) for f in restored], restored


# -- P2 #5: no stand-in is a value a pin may ask for -------------------------

LITERAL_PIN = (
    'Ref:\n  {"ID":"A","Note":"{}","Mode":"Active","Zone":"Copper7"}\n'
    '  filler\n{"ID":"B","Ref":"{}"}'
)


def _read_back_on(pin: str, text: str) -> list[bool]:
    fields = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]
    plan = {"fields": [{"selector": f[0], "name": f[1], "value": f[2]} for f in fields],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    commit = {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}
    tr = SimplexTransducer(
        _Agent([commit] + [{"type": "click"}] * 6), pinned={"ref": pin}
    )
    task = {**_task("r84-literal"), "instruction": (
        f"Open the record with Ref '{pin}' and set Mode to 'Active' and set "
        "Zone to 'Copper7'. Save it."
    )}  # fmt: skip
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    inputs = [_input(f[0], f[1], "") for f in fields]
    tr.act(_screen(*inputs, save, text=f"Ref: {pin}"), task)
    state = tr.get_state("r", "r84-literal")
    tr._v3.mark_read_back(state, text)
    return [w.read_back for w in tr._v3.ep(state).writes if not w.superseded]


@pytest.mark.parametrize("pin", ["{}", "[]", '{"\\u0000": ""}'])
def test_r84_no_stand_in_is_a_pinned_value(pin: str) -> None:
    text = LITERAL_PIN.replace('"{}"', json.dumps(pin))
    shows = rt._pin_check({"ref": pin})
    whole = [rt._shows_pins(t, {"ref": pin}) for t in tf.json_records(text)]
    apart = [
        shows([rt._current(p) for p in parts[:-1]], rt._current(parts[-1]))
        for parts in tf.current_record_parts(text)
    ]
    assert whole == [False, True], pin
    # Before R84: [True, True] for ``{}``, the stand-in read as ``Ref: {}``.
    assert apart == whole, pin
    assert not any(_read_back_on(pin, text)), pin


def test_r84_the_stand_in_names_no_field() -> None:
    line = "  " + tf._ROW_STAND_IN
    assert tf.value_below(line) is None and tf.starts_field(line)
    assert "\x00" not in tf._ROW_STAND_IN and tf._ROW_STAND_IN != "{}"
    assert not tf.record_ids(tf._ROW_STAND_IN)
    assert not rt._shows_pins(f"Ref:\n{line}", {"ref": "{}"})


# -- P2 #6: a history field asked for is read on its archived row -----------

PREVIOUS = [
    ("record", "record_identity", "Ref", "Beta"),
    ("write:previous", "write", "Previous Balance", "5"),
]
PREVIOUS_TEXT = 'Ref: Beta\nPrevious Balance:\n  5\n  {"ID":"A"}\n{"ID":"B"}'


def test_r84_a_history_field_asked_for_is_read_on_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Before R84: False, ``Previous Balance:`` then ``  5`` left out.
    assert _strict(PREVIOUS_TEXT, PREVIOUS)
    assert not _strict(PREVIOUS_TEXT.replace("  5", "  6"), PREVIOUS)
    monkeypatch.setattr(tob, "json_record_parts",
                        lambda t: [(r,) for r in tf.json_records(t)])  # fmt: skip
    assert _strict(PREVIOUS_TEXT, PREVIOUS)


ARCHIVED_WRITES = [
    INLINE_HISTORY,
    'History:\n  Note: x\n  Zone: Copper7\n  {"ID":"X","Ref":"Beta","Mode":"Active"}'
    '\n{"ID":"A","Ref":"Beta"}\n{"ID":"B"}',
    'History:\n  Mode: Active\n  Zone: Copper7\n  {"ID":"X"}\n'
    '{"ID":"A","Ref":"Beta"}\n{"ID":"B"}',
    'Ref: Beta\nHistory:\n  Results:\n    Zone: Copper7\n    Mode: Active\n'
    '    {"ID":"X"}\n{"ID":"A"}\n{"ID":"B"}',
]  # fmt: skip


@pytest.mark.parametrize("text", ARCHIVED_WRITES)
def test_r84_archived_rows_still_prove_no_write(text: str) -> None:
    assert not _strict(text, REF_ZONE), text
    assert not _strict(text, OBLIGATIONS), text


def test_r84_archived_rows_share_their_heading_once() -> None:
    counts = [_json_parts_chars(_archived(n)) for n in (64, 128, 256)]
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert counts[-1] <= 2 * len(_archived(256)), counts


# -- P2 #7: a look-up reads each query value once ----------------------------


def _visited(n: int) -> int:
    fs = frozenset
    view = []
    for _ in range(n):
        view += [
            {"id": fs(["A"]), "ref": fs(["Y"])},
            {"id": fs(["B"]), "ref": fs(["X"])},
        ]
    seen = [0]

    class Counted(frozenset):  # type: ignore[type-arg]
        def __iter__(self) -> Any:
            for x in frozenset.__iter__(self):
                seen[0] += 1
                yield x

    ids = {"ref": fs(["X"]), "id": Counted(["A", *(f"Z{i}" for i in range(n))])}
    assert not rt._Index(view).meets_any(ids)
    return seen[0]


def test_r84_a_look_up_reads_each_query_value_once() -> None:
    counts = [_visited(n) for n in (32, 64, 128)]
    # Before R84: 1,089 / 4,225 / 16,641 values read.
    assert all(c <= 2 * n for c, n in zip(counts, (32, 64, 128))), counts


# -- P2 #8: shared fallback labels are read once beside own headings ---------


def _fold_reads(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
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

    lines = [f"Currency option{i}: USD" for i in range(n)]
    for i in range(n):
        lines += [f"Heading{i}:", f'  {{"ID":"R{i}","Ref":"Beta"}}']
    monkeypatch.setattr(tob, "_write_verdicts", counted)
    try:
        assert not _strict("\n".join(lines), CURRENCY)
    finally:
        monkeypatch.undo()
    return reads[0]


def test_r84_a_fallback_fold_reads_shared_labels_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_fold_reads(monkeypatch, n) for n in (32, 64, 128)]
    # Before R84: 1,024 / 4,096 / 16,384 entries read.
    assert all(c <= 2 * n for c, n in zip(counts, (32, 64, 128))), counts


FOLD_CASES = [
    ("Currency option: EUR\nHeading:\n  " + '{"ID":"A","Ref":"Beta"}\n{"ID":"B"}', True),
    ("Currency option: EUR\nHeading:\n  Currency option: USD\n  "
     '{"ID":"A","Ref":"Beta"}\n{"ID":"B"}', False),
    ("Currency option: EUR\nHeading:\n  Billing Currency: EUR\n  "
     '{"ID":"A","Ref":"Beta","Currency option":"USD"}\n{"ID":"B"}', True),
    ("Billing Currency: EUR | Payment Currency: USD\nHeading:\n  "
     '{"ID":"A","Ref":"Beta","Billing Currency":"USD","Payment Currency":"EUR"}'
     '\n{"ID":"B"}', False),
]  # fmt: skip


@pytest.mark.parametrize(("text", "verified"), FOLD_CASES)
def test_r84_a_fold_of_runs_reads_as_the_whole_record(
    monkeypatch: pytest.MonkeyPatch, text: str, verified: bool
) -> None:
    assert _strict(text, CURRENCY) is verified, text
    monkeypatch.setattr(tob, "json_record_parts",
                        lambda t: [(r,) for r in tf.json_records(t)])  # fmt: skip
    assert _strict(text, CURRENCY) is verified, text


# -- P2 #9: a deep heading's indent is never copied into each sibling --------


def _deep(n: int) -> str:
    env = {f"r{i}": {"ID": f"R{i}", "Mode": "Active"} for i in range(n)}
    return " " * n + "Header:\n" + " " * (n + 4) + json.dumps(env)


def test_r84_a_deep_heading_indent_is_never_copied() -> None:
    counts = [_parts_chars(_deep(n)) for n in (32, 64, 128)]
    # Before R84: 2,387 / 6,835 / 21,931 chars, n + 2 spaces in each sibling.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert counts[-1] <= 2 * len(_deep(128)), counts


# -- P2 #10: a long heading is tested once whatever follows ------------------


def _tests_on(monkeypatch: pytest.MonkeyPatch, text: str) -> dict[str, int]:
    calls = {"_heads_below": 0, "_history_heading": 0, "_takes_next": 0}
    for name in calls:
        real = getattr(tf, name)

        def counted(
            line: str, *a: Any, _r: Any = real, _n: str = name, **k: Any
        ) -> Any:
            calls[_n] += len(line) > 100
            return _r(line, *a, **k)

        monkeypatch.setattr(tf, name, counted)
    try:
        rt._shows_pins(text, {"ref": "Beta"})
    finally:
        monkeypatch.undo()
    return calls


@pytest.mark.parametrize("tail", ["  footer", "ID: Q"])
def test_r84_a_long_heading_is_tested_once(
    monkeypatch: pytest.MonkeyPatch, tail: str
) -> None:
    got = [_tests_on(monkeypatch, f"{_long_heading(n)}\n{tail}") for n in (32, 64, 128)]
    # Before R84: 36 / 68 / 132 (``_heads_below``, footer) and 39 / 71 / 135
    # (``_history_heading``, ``ID: Q``) reads of the heading.
    assert got[0] == got[1] == got[2], got
    assert all(c <= 10 for c in got[-1].values()), got
