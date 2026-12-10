"""One record for every write, its identity kept private, each block its own
(Codex R73).

Every write confirmed or read back stands on one record: a record identity
exists that every one of them may be on at once, never one pair at a time.
What each write was seen on is kept as one short list of candidates for each
view that showed it, never multiplied across views. What the WAL keeps of an
identity names neither a key nor a value a screen showed. A record's block
holds its own lines alone, whatever heading, indent or divider sits around it.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import (
    R69_MODE_ZONE,
    _Agent,
    _claim,
    _input,
    _r44_ok,
    _r69_run,
    _r69_view,
    _task,
)
from test_transducer_record_identity import _form, _plan

from openadapt.simplex_transducer import (
    SimplexTransducer,
    SupervisorConfig,
    WriteAheadSagaLog,
)
from openadapt.transducer_fields import _blocks, _records, json_records, record_ids
from openadapt.transducer_v3_runtime import SavedWrite, _restored_records
from openadapt.transducer_write_intents import compile_write_obligations

MODE_ZONE = R69_MODE_ZONE.format(mode="Active", zone="Copper7")
FIELDS = [("#m", "Mode", "Active"), ("#z", "Zone", "Copper7")]
THREE = (
    "Open the record with Ref 'Beta' and set Mode to 'Active' and set Zone to"
    " 'Copper7' and set Flag to 'Coral9'. Save it."
)
FIELDS3 = [*FIELDS, ("#f", "Flag", "Coral9")]


def _both(name: str, text: str, prompt: str = MODE_ZONE) -> tuple[bool, bool]:
    tr, state, task = _r69_run(name, prompt, FIELDS)
    _r69_view(tr, task, text)
    return _r44_ok(compile_write_obligations(prompt), text), (
        _claim(tr, state) == "VERIFIED"
    )


def _views(name: str, texts: list[str], via: str, prompt: str, fields: Any) -> bool:
    tr, state, task = _r69_run(name, prompt, fields)
    for text in texts:
        if via == "screen":
            _r69_view(tr, task, text)
        else:
            tr._v3.mark_read_back(state, text)
    if via == "screen":
        return _claim(tr, state) == "VERIFIED"
    return all(w.read_back for w in tr._v3.ep(state).writes if not w.superseded)


# -- P1 #1: one record for every write at once, never one pair at a time ------


@pytest.mark.parametrize(("third", "verified"), [("A", False), ("B", True)])
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r73_three_writes_need_one_common_record(
    third: str, verified: bool, via: str
) -> None:
    texts = [
        '{"ID":"A","Key":"X","Ref":"Beta","Mode":"Active"}\n'
        '{"ID":"B","Key":"Y","Ref":"Beta","Mode":"Active"}',
        '{"Key":"Y","Ref":"Beta","Zone":"Copper7"}',
        f'{{"ID":"{third}","Ref":"Beta","Flag":"Coral9"}}',
    ]
    got = _views(f"r73-joint-{via}-{third}", texts, via, THREE, FIELDS3)
    assert got is verified


# -- P2 #1: one list of candidates per view, never their product --------------


KEYS = ["ID", "Key", "Code", "Number", "MRN", "Record ID"]


def test_r73_many_views_keep_candidates_linear() -> None:
    tr, state, _task_ = _r69_run("r73-linear", MODE_ZONE, FIELDS)
    for key in KEYS:
        rows = "\n".join(
            f'{{"{key}":"{key[0]}{j}","Ref":"Beta","Mode":"Active"}}' for j in range(4)
        )
        tr._v3.mark_read_back(state, rows)
    (mode,) = [w for w in tr._v3.ep(state).writes if w.value == "Active"]
    assert mode.read_back
    assert sum(len(view) for view in mode.record) <= 4 * len(KEYS)
    logged = json.dumps(tr._v3.record_markers(state))
    assert len(logged) < 20_000
    # A later record of one row of every view is still that record.
    one = ",".join(f'"{k}":"{k[0]}2"' for k in KEYS)
    tr._v3.mark_read_back(state, f'{{{one},"Ref":"Beta","Zone":"Copper7"}}')
    (zone,) = [w for w in tr._v3.ep(state).writes if w.value == "Copper7"]
    assert zone.read_back


def test_r73_many_views_still_refuse_another_record() -> None:
    tr, state, _task_ = _r69_run("r73-linear-no", MODE_ZONE, FIELDS)
    for key in KEYS:
        rows = "\n".join(
            f'{{"{key}":"{key[0]}{j}","Ref":"Beta","Mode":"Active"}}' for j in range(4)
        )
        tr._v3.mark_read_back(state, rows)
    other = ",".join(f'"{k}":"{k[0]}2"' for k in KEYS[:-1])
    tr._v3.mark_read_back(
        state, f'{{{other},"Record ID":"R9","Ref":"Beta","Zone":"Copper7"}}'
    )
    (zone,) = [w for w in tr._v3.ep(state).writes if w.value == "Copper7"]
    assert not zone.read_back


# -- P2 #3: a write shown again on another record may be on either ------------


@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r73_a_write_shown_again_elsewhere_joins_that_record(via: str) -> None:
    texts = [
        '{"ID":"A","Ref":"Beta","Mode":"Active"}',
        '{"ID":"B","Ref":"Beta","Mode":"Active","Flag":"Coral9"}',
        '{"ID":"B","Ref":"Beta","Zone":"Copper7"}',
    ]
    assert _views(f"r73-again-{via}", texts, via, THREE, FIELDS3)


# -- P1 #4: a reopened control is on the records that show it, never history --


def test_r73_reopened_controls_stay_on_the_records_showing_them() -> None:
    apart = (
        '{"ID":"A","Ref":"Beta","Mode":"Active"}\n'
        '{"ID":"B","Ref":"Beta","Zone":"Copper7"}'
    )
    tr, state, task = _r69_run("r73-reopen-apart", MODE_ZONE, FIELDS)
    _r69_view(tr, task, apart, FIELDS)
    assert _claim(tr, state) != "VERIFIED"
    together = '{"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}\n{"ID":"B"}'
    tr, state, task = _r69_run("r73-reopen-together", MODE_ZONE, FIELDS)
    _r69_view(
        tr, task, together.replace('{"ID":"B"}', '{"ID":"B","Ref":"Beta"}'), FIELDS
    )
    assert _claim(tr, state) == "VERIFIED"


@pytest.mark.parametrize(("second", "verified"), [("B", False), ("A", True)])
def test_r73_a_history_record_gives_no_candidate(second: str, verified: bool) -> None:
    tr, state, task = _r69_run(f"r73-history-{second}", MODE_ZONE, FIELDS)
    first = 'History:\n  {"ID":"Old"}\n{"ID":"A","Ref":"Beta"}'
    _r69_view(tr, task, first, [FIELDS[0]])
    _r69_view(tr, task, f'{{"ID":"{second}","Ref":"Beta","Zone":"Copper7"}}')
    assert (_claim(tr, state) == "VERIFIED") is verified


# -- P1 #5: a wrapper's key keeps its path, whatever the outer object has ----


def test_r73_a_repeated_outer_key_never_moves_another_key() -> None:
    a = '{"Ref":"Beta","record":{"Ref":"Beta","ID":"A","Mode":"Active"}}'
    assert record_ids(a)["record.id"] == frozenset({"A"})
    # A sub-entity is a record of its own (R76), never a key of its parent's.
    owner = '{"ID":"A","Mode":"x","Owner":{"ID":"S"}}'
    assert [record_ids(t) for t in json_records(owner)] == [
        {"id": frozenset({"A"}), "@primary.id": frozenset({"A"})},
        {"owner.id": frozenset({"S"}), "@primary.id": frozenset({"S"})},
    ]


@pytest.mark.parametrize(("second", "verified"), [("B", False), ("A", True)])
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r73_a_repeated_ref_in_a_wrapper_never_hides_the_id(
    second: str, verified: bool, via: str
) -> None:
    texts = [
        '{"Ref":"Beta","record":{"Ref":"Beta","ID":"A","Mode":"Active"}}',
        f'{{"Ref":"Beta","record":{{"ID":"{second}","Zone":"Copper7"}}}}',
    ]
    got = _views(f"r73-wrap-{via}-{second}", texts, via, MODE_ZONE, FIELDS)
    assert got is verified


# -- P1 #6, P1 #7, P2 #5: the WAL keeps no key nor value a screen showed ------


SECRET = "2718281828"


def _live(tmp_path: Path, name: str) -> tuple[SimplexTransducer, Path, dict[str, Any]]:
    prompt = (
        "Open the record with Ref 'Beta' and set Mode to 'Active' and set Flag to"
        " 'Copper7'. Save it."
    )
    task = {**_task(name), "instruction": prompt}
    wal = tmp_path / "wal.jsonl"
    live = SimplexTransducer(
        _Agent([_plan(("#m", "Mode", "Active"), ("#f", "Flag", "Copper7")),
                {"type": "done"}, _plan(("#z", "Zone", "North7"))]
               + [{"type": "click"}] * 3),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    live.act(_form("Ref: Beta", _input("#m", "Mode"), _input("#f", "Flag")), task)
    return live, wal, task


def test_r73_the_wal_keeps_no_screen_key_nor_value(tmp_path: Path) -> None:
    live, wal, task = _live(tmp_path, "r73-wal-keys")
    text = (
        f'{{"Ref":"Beta","MRN":"{SECRET}","{SECRET}":'
        '{"MRN":"A","Mode":"Active","Flag":"Copper7"}}'
    )
    live.act(_form(text), task)
    assert live.wal.is_commit_verified("r", "r73-wal-keys", 1)
    live.act(_form("Ref: Beta", _input("#z", "Zone")), task)
    on_disk = wal.read_text()
    assert "write_records" in on_disk
    assert SECRET not in on_disk
    for line in on_disk.splitlines():
        rows = json.loads(line).get("action_summary", {}).get("write_records", [])
        for row in rows:
            for view in row[5]:
                for c in view:
                    for k, v in c.items():
                        assert len(k) == 64 and all(len(x) == 64 for x in v)
    # The salt is logged once for the episode, never with every save.
    assert on_disk.count('"write_record_salt"') <= on_disk.count('"commit_index": 1,')


def test_r73_an_older_wal_s_plain_identity_still_constrains() -> None:
    w = SavedWrite("input|mode", "Active", 1)
    legacy = [1, "input|mode", "", "", "", {"id": ["A"], "ref": ["Beta"]}]
    assert _restored_records([w], [{"write_records": [legacy]}], "s") is None
    assert w.record and SECRET not in json.dumps(
        [[{k: sorted(v) for k, v in c.items()} for c in view] for view in w.record]
    )
    flat = json.dumps(
        [[{k: sorted(v) for k, v in c.items()} for c in view] for view in w.record]
    )
    assert '"A"' not in flat and "Beta" not in flat


@pytest.mark.parametrize(("final", "verified"), [("B", False), ("A", True)])
def test_r73_upgrading_an_older_wal_keeps_its_record(
    tmp_path: Path, final: str, verified: bool
) -> None:
    name = f"r73-upgrade-{final}"
    live, wal, task = _live(tmp_path, name)
    live.act(_form("ID: A | Ref: Beta | Mode: Active | Flag: Copper7"), task)
    assert live.wal.is_commit_verified("r", name, 1)
    live.act(_form("ID: A | Ref: Beta", _input("#z", "Zone")), task)
    # Rewrite what was logged as an older WAL logged it: one plain map.
    lines = []
    for line in wal.read_text().splitlines():
        rec = json.loads(line)
        summary = rec.get("action_summary", {})
        summary.pop("write_record_salt", None)
        if summary.get("write_records"):
            summary["write_records"] = [
                [*row[:5], {"id": ["A"], "ref": ["Beta"]}]
                for row in summary["write_records"]
            ]
        lines.append(json.dumps(rec))
    copy = tmp_path / "copy.jsonl"
    copy.write_text("\n".join(lines) + "\n")
    cold = SimplexTransducer(
        _Agent([{"type": "click"}] * 3),
        pinned={"ref": "Beta"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(copy),
    )
    cold.act(_form(f"ID: {final} | Ref: Beta | Mode: Active | Zone: North7"), task)
    restored = cold.get_state("r", name)
    assert restored.loaded_from_cold_wal
    (w,) = [w for w in cold._v3.ep(restored).writes if w.value == "North7"]
    assert w.confirmed is verified


@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r73_a_lone_surrogate_identity_hashes(via: str) -> None:
    text = '{"ID":"\\ud800","Ref":"Beta","Mode":"Active","Zone":"Copper7"}'
    assert _views(f"r73-surrogate-{via}", [text], via, MODE_ZONE, FIELDS)


# -- P1 #2: a heading over records is every record's, never what it holds -----


SHARED_HEADING = (
    "Ref: Beta\nResults:\n  ID: A\n    Mode: Active\n  ID: B\n    Zone: Copper7"
)


def test_r73_a_shared_heading_never_hands_one_record_another_s_fields() -> None:
    texts = json_records(SHARED_HEADING)
    assert len(texts) == 2
    assert "Zone" not in texts[0] and "Mode" not in texts[1]
    assert all("Results:" in t and "Ref: Beta" in t for t in texts)
    assert _both("r73-heading", SHARED_HEADING) == (False, False)


def _heading_size(n: int) -> int:
    rows = "\n".join(f"  ID: R{i}\n    Mode: Active" for i in range(n))
    return sum(len(t) for t in json_records(f"Ref: Beta\nResults:\n{rows}"))


def test_r73_a_shared_heading_projects_in_linear_output() -> None:
    sizes = [_heading_size(n) for n in (20, 40, 80)]
    assert sizes[1] <= 2.2 * sizes[0] and sizes[2] <= 2.2 * sizes[1]
    assert sizes[2] < 80 * 80


# -- P1 #3: an indented line below a JSON record is that record's -------------


def test_r73_an_indented_line_below_json_is_that_record_s() -> None:
    text = '{"ID":"A","Ref":"Beta"}\n  Mode: Active\n\nID: B\nRef: Beta\nZone: Copper7'
    texts = json_records(text)
    assert len(texts) == 2
    assert "Mode" in texts[0] and "Mode" not in texts[1]
    assert _both("r73-json-child", text) == (False, False)


# -- P2 #2: an identity indented inside a record is that record's field -------


def test_r73_an_indented_identity_is_a_field_of_its_record() -> None:
    text = (
        "ID: A\n  Mode: Active\n  Key: X\n  Zone: Copper7\n  Ref: Beta\n"
        "ID: B\n  Key: Y\n  Ref: Beta"
    )
    texts = json_records(text)
    assert len(texts) == 2
    assert record_ids(texts[0]) == {
        "id": frozenset({"A"}),
        "key": frozenset({"X"}),
        "ref": frozenset({"Beta"}),
        "@primary.id": frozenset({"A"}),
        "@primary.key": frozenset({"X"}),
        "@primary.ref": frozenset({"Beta"}),
    }
    assert _both("r73-indented-id", text) == (True, True)


# -- P2 #4: a value of punctuation is a value, never a divider ----------------


def test_r73_a_punctuation_value_below_its_label_stays() -> None:
    text = 'Ref: Beta\nSeparator:\n/\n{"ID":"A","Mode":"Active"}\n{"ID":"B"}'
    texts = json_records(text)
    assert len(texts) == 2 and all("Separator:\n/" in t for t in texts)
    divided = '{"ID":"A"}\n---\n{"ID":"B"}\n* * *\n{"ID":"C"}'
    assert not any("---" in t or "* * *" in t for t in json_records(divided))


# -- P2 #6: plain record heads are read in linear time ------------------------


def _blocks_time(n: int) -> float:
    rows, found, _places, _b = _records("\n".join(f"ID: {i}" for i in range(n)))
    plain = [k for k, (p, _paths, _h) in found.items() if not p]
    start = time.perf_counter()
    _blocks(rows, found, plain)
    return time.perf_counter() - start


def test_r73_plain_heads_are_blocked_in_linear_time() -> None:
    times = [min(_blocks_time(n) for _ in range(3)) for n in (2000, 4000, 8000, 16000)]
    # 8x the rows: about 8x the time when linear, 64x when quadratic.
    assert times[3] < 30 * max(times[0], 1e-4)


def test_r73_a_search_given_up_never_drops_a_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openadapt import transducer_v3_runtime as rt

    monkeypatch.setattr(rt, "_JOINT_STEPS", 1)
    two = [{"a": frozenset({"1"})}, {"a": frozenset({"2"})}]
    other = [{"b": frozenset({"1"})}, {"b": frozenset({"2"})}]
    assert rt._jointly([two, other]) is None
    # Not known whether one record holds them: every view kept, never
    # replaced by the newer, and nothing it judges is confirmed.
    assert rt._next_views([two], other) == [two, other]
    w = SavedWrite("input|mode", "Active", 1, in_form=True, confirmed=True)
    w.record = [two]
    assert not rt._consistent([(w, other)], [w])
