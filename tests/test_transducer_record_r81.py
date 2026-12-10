"""A WAL whose views, salt or markers are not as logged fails closed, a
retry after a failed restore never verifies, no unversioned echo digest
ever echoes, history stays history when a child is read apart, a record's
own field stands against what its records share, a child's identity never
parts its parent from the pin, a repaired checkpoint stands, an enum is
redacted as JSON writes it, and look-ups, record parts and pin checks stay
linear (Codex R81).

A WAL row whose views hold an empty view (``[[]]``), a summary whose
``write_records`` is no list (``null``), or digest rows logged with no
salt leave the writes logged with them contradicted. A restore is done
whole or not at all, and ``contradicted_values`` not shaped as a list
fails closed. An echo digest this code logs is versioned
(:data:`~openadapt.transducer_v3_runtime._ECHO_TAG`); one an older WAL
logged, unversioned, echoes nothing. A sub-entity read apart from a line
history holds keeps the line's indent. A record's own field under a label
stands against the same label in what records share. A child's identity
is read apart before a plain line is weighed against it. A salt malformed
in an older checkpoint never outlives a later checkpoint that logs a good
one. A ``str`` or ``int`` enum is redacted as its JSON scalar. A look-up
on a key most candidates lack skips the rest by runs; an envelope's
identity and a sibling block are one shared part; and a pin check reads
a heading's lines once.
"""

from __future__ import annotations

import json
import shutil
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import (
    _Agent,
    _claim,
    _input,
    _r69_run,
    _r69_view,
    _task,
)
from test_transducer_record_identity import _form, _plan
from test_transducer_record_r75 import FIELDS, MODE_ZONE, _views
from test_transducer_record_r78 import (
    FINAL,
    _cold,
    _restarts,
    _rewrite,
    _run,
    _strict,
    _walk,
)
from test_transducer_record_r79 import R71_PROMPT, SALT, _commit_with, _two_commits
from test_transducer_record_r80 import (
    CURRENCY,
    LIVE,
    ON_B,
    SHARED_PIN_PARENT,
    _heading_rows,
    _parts_chars,
    _ratios,
)

from openadapt import transducer_fields as tf
from openadapt import transducer_obligations as tob
from openadapt import transducer_v3_runtime as rt
from openadapt.simplex_transducer import (
    OpaqueCredentialVault,
    SimplexTransducer,
    SupervisorConfig,
    WriteAheadSagaLog,
)

# -- P1 #1, #2: views and salts not as logged fail closed ----------------------


def _rows(fn: Any) -> Any:
    def fix(d: dict[str, Any]) -> dict[str, Any]:
        rows = d.get("write_records")
        if not isinstance(rows, list):
            return d
        return {**d, "write_records": [fn(r) for r in rows]}

    return lambda obj: _walk(obj, fix)


def _set_key(key: str, value: Any, drop: bool = False) -> Any:
    def fix(d: dict[str, Any]) -> dict[str, Any]:
        if key not in d:
            return d
        return {k: v for k, v in d.items() if k != key} if drop else {**d, key: value}

    return lambda obj: _walk(obj, fix)


EDITS = [
    _rows(lambda r: [*r[:5], [[]]]),
    _rows(lambda r: [*r[:5], [*r[5], []]]),
    _set_key("write_records", None),
    _set_key("write_records", "invalid"),
    _rows(lambda r: 17),
    _set_key("write_record_salt", None, drop=True),
]
EDIT_IDS = [
    "empty-view",
    "one-empty-view",
    "rows-null",
    "rows-str",
    "row-int",
    "no-salt",
]


@pytest.mark.parametrize("at", range(len(EDITS)), ids=EDIT_IDS)
def test_r81_views_or_salt_not_as_logged_fail_closed(tmp_path: Path, at: int) -> None:
    name = f"r81-views-{EDIT_IDS[at]}"
    live, cold, logged = _two_commits(tmp_path, name, ON_B, "zz-unused", EDITS[at])
    assert "write_record_salt" in logged or "write_records" in logged
    # Before R81: live COMPLETED_UNVERIFIED, cold VERIFIED on ``ID: B``.
    assert live == "COMPLETED_UNVERIFIED" and cold != "VERIFIED", (live, cold)


def test_r81_a_view_must_hold_a_candidate() -> None:
    ok = "ab" * 32
    for views in ([[]], [[{ok: [ok]}], []]):
        w = rt.SavedWrite("input|mode", "Active", 1, confirmed=True, read_back=True)
        row = [1, "input|mode", "", "", "", views]
        rt._restored_records([w], [{"write_records": [row], "write_record_salt": SALT}],
                             SALT)  # fmt: skip
        assert w.contradicted and not w.read_back and w.record == [], views
    for rows in (None, "x", 17, {}):
        w = rt.SavedWrite("input|mode", "Active", 1, confirmed=True, read_back=True)
        rt._restored_records([w], [{"write_records": rows, "write_record_salt": SALT}],
                             SALT)  # fmt: skip
        assert w.contradicted and not w.read_back, rows


def test_r81_digest_rows_with_no_salt_fail_closed() -> None:
    ok = "ab" * 32
    w = rt.SavedWrite("input|mode", "Active", 1, confirmed=True, read_back=True)
    row = [1, "input|mode", "", "", "", [[{ok: [ok]}]]]
    got = rt._restored_records([w], [{"write_records": [row]}], SALT)
    assert got is None and w.contradicted and not w.read_back
    # An older WAL's plain identity, no digest in it, is made digests here.
    w = rt.SavedWrite("input|mode", "Active", 1, read_back=True)
    row = [1, "input|mode", "", "", "", {"id": ["A"]}]
    rt._restored_records([w], [{"write_records": [row]}], SALT)
    assert not w.contradicted and w.record


# -- P1 #3: a failed restore never leaves a retry able to verify --------------


@pytest.mark.parametrize("value", [17, None, "x", {"a": 1}, [17, ["m"]]])
def test_r81_malformed_contradicted_values_fail_closed(
    tmp_path: Path, value: Any
) -> None:
    name = f"r81-values-{abs(hash(json.dumps(value)))}"
    live, task = _run(tmp_path / "wal.jsonl", name)
    _r69_view(live, task, '{"ID":"A","Ref":"Beta","Mode":"Inactive"}',
              [("#m", "Mode", "Pending")])  # fmt: skip
    copy = tmp_path / "copy.jsonl"
    shutil.copy(tmp_path / "wal.jsonl", copy)
    _rewrite(copy, _set_key("contradicted_values", value))
    assert "contradicted_values" in copy.read_text()
    cold = _cold(copy)
    for _ in range(2):  # the retry too
        _r69_view(cold, task, FINAL)
    _r69_view(live, task, FINAL)
    claims = [_claim(tr, tr.get_state("r", name)) for tr in (live, cold)]
    # Before R81: TypeError, then the retry VERIFIED.
    assert claims == ["COMPLETED_UNVERIFIED"] * 2, claims


def test_r81_a_restore_is_whole_or_not_at_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "r81-atomic"
    live, task = _run(tmp_path / "wal.jsonl", name)
    _r69_view(live, task, '{"ID":"A","Ref":"Beta","Mode":"Inactive"}',
              [("#m", "Mode", "Pending")])  # fmt: skip
    cold = _cold(tmp_path / "wal.jsonl")
    real, calls = rt._restored_records, [0]

    def boom(*a: Any, **k: Any) -> Any:
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("synthetic restore failure")
        return real(*a, **k)

    monkeypatch.setattr(rt, "_restored_records", boom)
    with pytest.raises(RuntimeError):
        _r69_view(cold, task, FINAL)
    state = cold.get_state("r", name)
    ep = cold._v3.ep(state)
    assert not ep.writes_restored and not ep.writes
    _r69_view(cold, task, FINAL)
    _r69_view(live, task, FINAL)
    assert calls[0] >= 2 and ep.writes_restored
    claims = [_claim(tr, tr.get_state("r", name)) for tr in (live, cold)]
    assert claims == ["COMPLETED_UNVERIFIED"] * 2, claims


# -- P1 #4: no unversioned echo digest echoes ----------------------------------


def _unversioned(value: str) -> Any:
    """``contradicted_values`` as a WAL before R81 logged ``value``: its
    salted digest, untagged (what :mod:`openadapt` at ``3916187`` wrote for
    any value, periods too)."""
    salts: list[str] = []

    def fix(d: dict[str, Any]) -> dict[str, Any]:
        if isinstance(d.get("write_record_salt"), str):
            salts.append(d["write_record_salt"])
        if isinstance(d.get("contradicted_values"), list) and salts:
            old = rt._identity_digest(salts[-1], rt._CONTRADICTED, value)
            d = {**d, "contradicted_values": [
                [m[0], m[1], old, m[3]] for m in d["contradicted_values"]
            ]}  # fmt: skip
        return d

    return lambda obj: _walk(obj, fix)


@pytest.mark.parametrize("value", ["." * 65, "." * 200, "-" * 100, "!!!", "Inactive"])
def test_r81_an_unversioned_echo_digest_echoes_nothing(
    tmp_path: Path, value: str
) -> None:
    text = json.dumps({"ID": "A", "Ref": "Beta", "Mode": value})
    name = f"r81-legacy-{abs(hash(value))}"
    live, first, second = _restarts(tmp_path, name, text, value, _unversioned(value))
    # Before R81 (``"." * 65``): live unverified, both restarts VERIFIED; an
    # untagged digest of any value echoes nothing now, whatever it was.
    assert first == second == "COMPLETED_UNVERIFIED", (live, first, second)
    if not rt._said(value):
        assert live == "COMPLETED_UNVERIFIED", live


@pytest.mark.parametrize("value", ["." * 65, "-" * 100, "Inactive"])
def test_r81_a_versioned_echo_restarts_as_live(tmp_path: Path, value: str) -> None:
    text = json.dumps({"ID": "A", "Ref": "Beta", "Mode": value})
    live, first, second = _restarts(tmp_path, f"r81-tagged-{len(value)}", text, value)
    assert live == first == second, (live, first, second)
    logged = (tmp_path / "one.jsonl").read_text()
    if rt._said(value):
        assert f'"{rt._ECHO_TAG}' in logged


def test_r81_echo_digests_are_versioned() -> None:
    ep = rt.V3EpisodeState()
    got = rt._echo_digest(ep, "mode", rt._TEXT, "Inactive", 1)
    assert got.startswith(rt._ECHO_TAG) and rt._is_echo_digest(got)
    assert rt._echo_digest(ep, "mode", rt._TEXT, "." * 65, 1) == ""
    plain = rt._identity_digest(ep.record_salt, rt._CONTRADICTED, "Inactive")
    assert not rt._is_echo_digest(plain) and rt._is_echo_digest(rt._ECHO_TAG + plain)


# -- P1 #5: a child read apart never lifts history out of its block ----------

ARCHIVED_CHILD = (
    'History:\n  Note: old\n  {"ID":"A","Ref":"Beta","Mode":"Active",'
    '"Zone":"Copper7","Owner":{"ID":"S"}}'
)


def test_r81_a_child_read_apart_keeps_history_s_indent() -> None:
    # Before R81: True, the archived row projected out to column 0.
    assert not _strict(ARCHIVED_CHILD)
    out = tf.without_sub_entities(ARCHIVED_CHILD)
    assert out.splitlines()[2].startswith('  {"ID": "A"') and '"S"' not in out


@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r81_an_archived_parent_never_reads_back(via: str) -> None:
    assert not _views(f"r81-archived-child-{via}", [ARCHIVED_CHILD], via)


# -- P1 #6: a record's own field stands against what records share -----------

SHARED_EUR = (
    "Billing Currency: EUR\n"
    '{"ID":"A","Ref":"Beta","Billing Currency":"USD"}\n'
    '{"ID":"B","Payment Currency":"EUR"}'
)


def test_r81_a_shared_field_never_overrides_the_record_s_own() -> None:
    # Before R81: True, the shared ``Billing Currency: EUR`` proving A's.
    assert not _strict(SHARED_EUR, CURRENCY)
    # A record's own field agreeing, or none of it, still stands.
    assert _strict(SHARED_EUR.replace('"USD"', '"EUR"'), CURRENCY)
    assert _strict(SHARED_EUR.replace(',"Billing Currency":"USD"', ""), CURRENCY)
    # An identity read so too: the record's own ``Ref`` against the shared one.
    assert not _strict('Ref: Beta\n{"ID":"A","Ref":"Old","Mode":"Active",'
                       '"Zone":"Copper7"}\n{"ID":"B"}')  # fmt: skip


# -- P2 #7: a child's identity never parts its parent from the pin ------------


@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r81_a_child_s_identity_never_blocks_its_parent(via: str) -> None:
    text = SHARED_PIN_PARENT.replace('"ID":"S",', '"ID":"S","Ref":"Old",')
    assert '"Ref":"Old"' in text
    # Before R81: ``Ref: Beta`` read as a record apart from the child's ``Old``.
    assert _views(f"r81-child-ref-{via}", [text], via)


# -- P2 #8: a two-line archived identity never parts the live record ----------

TWO_LINE = LIVE + "\nHistory:\n  Ref:\n    Old"


@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r81_a_two_line_archived_identity_never_parts_it(via: str) -> None:
    assert _strict(TWO_LINE)
    assert rt._shows_pins(TWO_LINE, {"ref": "Beta"})
    # Before R81: strict, screen and read-back all failed.
    assert _views(f"r81-two-line-{via}", [TWO_LINE], via)


# -- P2 #9: an older malformed salt never invalidates a repaired checkpoint ---


def test_r81_a_repaired_checkpoint_stands(tmp_path: Path) -> None:
    name = "r81-repaired"
    task = {**_task(name), "instruction": R71_PROMPT}
    wal = tmp_path / "wal.jsonl"
    live = SimplexTransducer(
        _Agent([_plan(("#m", "Mode", "Active"), ("#f", "Flag", "Copper7")),
                {"type": "done"}, _plan(("#z", "Zone", "North7"))]
               + [{"type": "click"}] * 3),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    live.act(_form("Ref: Beta", _input("#m", "Mode"), _input("#f", "Flag")), task)
    live.act(_form("ID: A | Ref: Beta | Mode: Active | Flag: Copper7"), task)
    live.act(_form("ID: A | Ref: Beta", _input("#z", "Zone")), task)
    one = tmp_path / "one.jsonl"
    shutil.copy(wal, one)
    _rewrite(one, _set_key("write_record_salt", "bad"))

    def cold(path: Path) -> SimplexTransducer:
        return SimplexTransducer(
            _Agent([{"type": "click"}] * 3),
            pinned={"ref": "Beta"},
            config=SupervisorConfig(require_fresh_view_for_saves=False),
            wal=WriteAheadSagaLog(path),
        )

    first = cold(one)
    first.act(_form("ID: A | Ref: Beta | Mode: Active | Flag: Copper7 | Zone: North7"),
              task)  # fmt: skip
    assert _claim(first, first.get_state("r", name)) == "VERIFIED"
    two = tmp_path / "two.jsonl"
    shutil.copy(one, two)
    assert two.read_text() != wal.read_text()
    second = cold(two)
    second.act(_form("ID: A | Ref: Beta | Mode: Active | Zone: North7"), task)
    # Before R81: COMPLETED_UNVERIFIED, the older ``bad`` salt still read.
    assert _claim(second, second.get_state("r", name)) == "VERIFIED"


# -- P2 #10: an enum is redacted as JSON writes it ----------------------------


class _Mode(str, Enum):
    ACTIVE = "Active"
    HIDDEN = "93827164"


class _Num(IntEnum):
    SECRET = 93827164
    SEVEN = 7


def test_r81_a_str_enum_is_redacted_as_json_writes_it(tmp_path: Path) -> None:
    raw = {"metadata": {_Mode.ACTIVE: _Mode.HIDDEN, "list": [_Mode.HIDDEN]}}
    logged = _commit_with(tmp_path, "r81-enum", "93827164", raw)
    assert len(logged.splitlines()) >= 2
    # Before R81: ``{"Mode.ACTIVE": "Mode.HIDDEN"}``.
    assert '"metadata": {"Active": "vault://pw", "list": ["vault://pw"]}' in logged
    assert "_Mode" not in logged and "93827164" not in logged


def test_r81_an_int_enum_is_redacted_as_json_writes_it(tmp_path: Path) -> None:
    raw = {"metadata": {_Num.SECRET: _Num.SEVEN, "n": _Num.SECRET, _Num.SEVEN: 1}}
    logged = _commit_with(tmp_path, "r81-intenum", "93827164", raw)
    assert '"metadata": {"7": 1, "n": "vault://pw", "vault://pw": 7}' in logged
    vault = OpaqueCredentialVault({"pw": "93827164"})
    assert vault.redact({_Mode.ACTIVE: _Mode.HIDDEN}) == {"Active": "vault://pw"}
    out = vault.redact({_Mode.ACTIVE: "x"})
    assert type(next(iter(out))) is str


# -- P2 #11: a look-up on a key most lack skips the rest by runs --------------


class _Counted(list):  # type: ignore[type-arg]
    reads = [0]

    def __getitem__(self, i: Any) -> Any:
        _Counted.reads[0] += 1
        return super().__getitem__(i)

    def __iter__(self) -> Any:
        for c in super().__iter__():
            _Counted.reads[0] += 1
            yield c


def _majority_missing(n: int) -> int:
    """Candidates read disproving ``n`` saved ``ID=A`` rows, each under its
    own wrapper, against ``n`` rows of ``ID=B`` then ``n + 1`` of ``Key=K``."""
    fs = frozenset
    gone = [{"id": fs({"B"}), f"b{i}": fs("x")} for i in range(n)]
    gone += [{"key": fs({"K"}), f"k{i}": fs("x")} for i in range(n + 1)]
    index = rt._Index(gone)
    index.view = _Counted(index.view)
    _Counted.reads[0] = 0
    for i in range(n):
        c = {"id": fs({"A"}), f"w{i}": fs("x")}
        hit = next(g for g in index.each(c) if rt._meet(c, g) is not None)
        assert "key" in hit
    return _Counted.reads[0]


def test_r81_a_majority_missing_look_up_reads_linearly() -> None:
    counts = [_majority_missing(n) for n in (16, 32, 64, 128)]
    # Before R81: 272 / 1,056 / 4,160 / 16,512.
    assert counts == [16, 32, 64, 128], counts


def test_r81_a_look_up_skipping_runs_keeps_view_order() -> None:
    fs = frozenset
    view = [{"id": fs({f"R{i % 3}"})} if i % 4 else {"key": fs("K")} for i in range(13)]
    index = rt._Index(view)
    for ids in ({"id": fs({"R1"})}, {"id": fs({"R0", "R2"})}, {"key": fs("K")}):
        want = [c for c in view if rt._meet(dict(ids), c) is not None]
        assert index.partners(ids) == want, ids
    sparse = [{f"w{i}": fs("x")} for i in range(64)]
    index = rt._Index(sparse)
    assert index.partners({"w3": fs("x")}) == sparse
    assert index.partners({"w3": fs("y")}) == sparse[:3] + sparse[4:]


def test_r81_sparse_wrappers_still_read_linearly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_transducer_record_r80 import _partner_visits

    for n, (yielded, meets) in zip(
        (16, 32, 64), [_partner_visits(monkeypatch, n) for n in (16, 32, 64)]
    ):
        assert meets <= 2 * n and yielded <= 2 * n, (n, yielded, meets)


# -- P2 #12: an envelope's identity and a sibling block are shared once -------


def _identity_envelope(n: int) -> str:
    env: dict[str, Any] = {"Ref": "x" * (16 * n)}
    env.update({f"r{i}": {"ID": f"R{i}", "Mode": "Active"} for i in range(n)})
    return json.dumps(env)


def _note_below(n: int) -> str:
    env = {f"r{i}": {"ID": f"R{i}", "Mode": "Active"} for i in range(n)}
    return "Ref: Beta\n" + json.dumps(env) + "\n  Note: " + "y" * (16 * n)


@pytest.mark.parametrize(
    "make", [_identity_envelope, _note_below], ids=["identity", "note"]
)
def test_r81_record_parts_share_identity_and_blocks(make: Any) -> None:
    counts = [_parts_chars(make(n)) for n in (32, 64, 128)]
    # Before R81: ~4x a doubling (18,028 / 68,844 / 268,836 for identity).
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert len(tf.current_record_parts(make(4))) == 4


ENVELOPE_CASES = [
    '{"Ref":"Beta","a":{"ID":"A","Mode":"Active","Zone":"Copper7"},'
    '"b":{"ID":"B","Mode":"Inactive"}}',
    '{"ID":"E","Ref":"Beta","a":{"ID":"A","Mode":"Active","Zone":"Copper7"},'
    '"b":{"ID":"B","Mode":"Active"}}',
    '{"Ref":"Beta","g":{"ID":"G","a":{"ID":"A","Mode":"Active","Zone":"Copper7"},'
    '"b":{"ID":"B","Ref":"Beta"}}}',
    'Ref: Beta\n{"a":{"ID":"A","Mode":"Active"},"b":{"ID":"B","Mode":"Active"}}\n'
    "  Zone: Copper7",
    'Ref: Beta\n{"a":{"ID":"A","Mode":"Active"},"b":{"ID":"B","Mode":"Inactive"}}\n'
    "  Zone: Copper7",
    # Read whole, as the parts would not read as the line does: an object
    # kept beside the records, a record naming no identity below one that
    # does, a history key on the way, an identity held below the record.
    '{"Ref":"Beta","meta":{"x":"1"},"a":{"ID":"A","Mode":"Active","Zone":"Copper7"},'
    '"b":{"ID":"B","Mode":"Active"}}',
    '{"Ref":"Beta","a":{"Mode":"Active","Zone":"Copper7"},"b":{"Mode":"Inactive"}}',
    '{"Ref":"Beta","Previous ID":"Z","a":{"ID":"A","Mode":"Active","Zone":"Copper7"},'
    '"b":{"ID":"B","Mode":"Active"}}',
    '{"Ref":"Beta","History":{"a":{"ID":"A","Mode":"Active"},"b":{"ID":"B"}}}',
    '{"Ref":"Beta","a":{"Mode":"Active","Zone":"Copper7","data":{"Key":"K"}},'
    '"b":{"ID":"B","Mode":"Active"}}',
]  # fmt: skip


@pytest.mark.parametrize("text", ENVELOPE_CASES)
def test_r81_shared_parts_read_as_the_whole_record(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """Each record read from its parts is read as the joined record was."""
    assert [rt._record_ids_in(p, [], SALT) for p in tf.current_record_parts(text)] == [
        rt._record_ids_of(t, [], SALT) for t in tf.current_records(text)
    ]

    def state_after(joined: bool) -> list[tuple[Any, ...]]:
        if joined:
            monkeypatch.setattr(
                rt,
                "current_record_parts",
                lambda t, keep=(): [(r,) for r in tf.current_records(t, keep)],
            )
        try:
            tr, state, _t = _r69_run(f"r81-parts-{joined}-{abs(hash(text))}", MODE_ZONE,
                                     FIELDS)  # fmt: skip
            tr._v3.ep(state).record_salt = SALT
            tr._v3.mark_read_back(state, text)
            return [
                (w.read_back, w.contradicted, w.record) for w in tr._v3.ep(state).writes
            ]
        finally:
            monkeypatch.undo()

    assert state_after(False) == state_after(True)
    for o in ([("record", "record_identity", "Ref", "Beta")], None):
        args = (text, o) if o else (text,)
        apart = _strict(*args)
        monkeypatch.setattr(tob, "json_record_parts",
                            lambda t: [(r,) for r in tf.json_records(t)])  # fmt: skip
        try:
            assert _strict(*args) == apart, (text, o)
        finally:
            monkeypatch.undo()


# -- P2 #13: a pin check reads a heading's lines once -------------------------


def _pin_chars(monkeypatch: pytest.MonkeyPatch, text: str) -> int:
    total = [0]
    real = rt._pins_in

    def counted(t: str, pins: Any) -> Any:
        total[0] += len(t)
        return real(t, pins)

    monkeypatch.setattr(rt, "_pins_in", counted)
    try:
        assert rt._shows_pins(text, {"ref": "Beta"})
    finally:
        monkeypatch.undo()
    return total[0]


def test_r81_a_pin_check_reads_shared_heading_lines_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_pin_chars(monkeypatch, _heading_rows(n)) for n in (16, 32, 64)]
    # Before R81: 5,342 / 20,414 / 79,742 for inputs of 798 / 1,598 / 3,198.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert counts[-1] <= 4 * len(_heading_rows(64)), counts
