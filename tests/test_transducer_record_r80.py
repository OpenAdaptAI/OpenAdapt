"""A WAL's salt and digests not shaped as they are logged fail closed, a
period an older WAL digested echoes nothing, a restored marker is no
string a write may ask for, a child is never its parent's record however
a pin is shared, a strict read reads one record's own fields, a caller's
data is redacted whatever it holds, history never parts a live record from
its pin, and look-ups, record parts and phrase scans stay linear (Codex
R80).

A salt the WAL logs that is no salt (``""``, ``null``, ``17``) or a
record's digests that are none (``null``, ``[]``, ``"invalid"``) leave the
writes logged with them contradicted, never verified on another record.
What :mod:`openadapt` logged for ``.`` before R79 (its digest) restores as
the bare marker. A :class:`~openadapt.transducer_v3_runtime._RestoredDigest`
is no ``str``: it never equals a value written. A sub-entity of the pin's
record is never kept beside it, by the pin it shares or its own. A strict
read picks, owns labels on and proves every value on one record's own
fields. A :class:`~openadapt.transducer_v3_runtime.LoggedDigest` a caller
hands in is redacted as any string is, and a key a caller logs is redacted
as JSON writes it. A history row's identity names no record beside the
live one. A look-up yields its candidates one by one; the text records
share (a heading's lines, an envelope's fields) is one part of each; and a
phrase is found by one pass over the text's tokens.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import (
    R69_MODE_ZONE,
    _Agent,
    _claim,
    _input,
    _r69_run,
    _r69_view,
    _screen,
    _task,
)
from test_transducer_record_r75 import FIELDS, MODE_ZONE, _views
from test_transducer_record_r78 import _cold, _restarts, _strict, _walk
from test_transducer_record_r79 import SALT, _commit_with, _two_commits

from openadapt import _evidence
from openadapt import transducer_fields as tf
from openadapt import transducer_v3_runtime as rt
from openadapt.simplex_transducer import (
    OpaqueCredentialVault,
    SimplexTransducer,
    WriteAheadSagaLog,
)

# -- P1 #1: a salt or digest not shaped as one fails closed --------------------

ON_B = "ID: B | Ref: Beta | Mode: Active | Zone: North7"


def _set_salt(value: Any) -> Any:
    def edit(obj: Any) -> Any:
        return _walk(
            obj,
            lambda d: (
                {**d, "write_record_salt": value} if "write_record_salt" in d else d
            ),
        )

    return edit


def _set_digests(value: Any) -> Any:
    def fix(d: dict[str, Any]) -> dict[str, Any]:
        rows = d.get("write_records")
        if not isinstance(rows, list):
            return d
        out = []
        for row in rows:
            views = [
                [{k: value for k in c} for c in view] for view in row[5]
            ]  # every candidate's digests
            out.append([*row[:5], views])
        return {**d, "write_records": out}

    return lambda obj: _walk(obj, fix)


@pytest.mark.parametrize(
    "edit",
    [_set_salt(""), _set_salt(None), _set_salt(17)]
    + [_set_digests(None), _set_digests([]), _set_digests("invalid")],
    ids=[
        "salt-empty",
        "salt-null",
        "salt-int",
        "digest-null",
        "digest-empty",
        "digest-str",
    ],
)
def test_r80_a_malformed_salt_or_digest_fails_closed(tmp_path: Path, edit: Any) -> None:
    name = f"r80-malformed-{abs(hash(edit))}"
    live, cold, logged = _two_commits(tmp_path, name, ON_B, "zz-unused", edit)
    assert "write_record_salt" in logged
    # Before R80: live COMPLETED_UNVERIFIED, cold VERIFIED on ``ID: B``.
    assert live == "COMPLETED_UNVERIFIED" and cold != "VERIFIED", (live, cold)


@pytest.mark.parametrize("payload", [None, [], "invalid", {}, 17])
def test_r80_a_candidate_s_digests_must_be_digests(payload: Any) -> None:
    ok = "ab" * 32
    w = rt.SavedWrite("input|mode", "Active", 1, confirmed=True, read_back=True)
    row = [1, "input|mode", "", "", "", [[{ok: payload}]]]
    rt._restored_records([w], [{"write_records": [row], "write_record_salt": SALT}],
                         SALT)  # fmt: skip
    assert w.contradicted and not w.read_back and w.record == []
    # A record showing no identity (``{}``) and no views at all stay.
    for views in ([[{}]], []):
        w = rt.SavedWrite("input|mode", "Active", 1, read_back=True)
        row = [1, "input|mode", "", "", "", views]
        rt._restored_records([w], [{"write_records": [row], "write_record_salt": SALT}],
                             SALT)  # fmt: skip
        assert not w.contradicted and w.read_back, views


@pytest.mark.parametrize("salt", ["", None, 17, [SALT], "ab" * 15])
def test_r80_a_salt_that_is_no_salt_contradicts(salt: Any) -> None:
    ok = "ab" * 32
    w = rt.SavedWrite("input|mode", "Active", 1, confirmed=True, read_back=True)
    row = [1, "input|mode", "", "", "", [[{ok: [ok]}]]]
    got = rt._restored_records(
        [w], [{"write_records": [row], "write_record_salt": salt}], SALT
    )
    assert got is None and w.contradicted and not w.read_back, salt


# -- P1 #2: a period an older WAL digested echoes nothing ---------------------


def _r3916187(obj: Any) -> Any:
    """``contradicted_values`` as R79's parent logged a value of periods:
    its salted digest, never ``""``."""
    salts: list[str] = []

    def fix(d: dict[str, Any]) -> dict[str, Any]:
        if isinstance(d.get("write_record_salt"), str):
            salts.append(d["write_record_salt"])
        if "contradicted_values" in d and salts:
            d = {**d, "contradicted_values": [
                [m[0], m[1], m[2] or rt._identity_digest(salts[-1], rt._CONTRADICTED, "."), m[3]]
                for m in d["contradicted_values"]
            ]}  # fmt: skip
        return d

    return _walk(obj, fix)


def test_r80_an_older_period_digest_restores_as_none(tmp_path: Path) -> None:
    text = '{"ID":"A","Ref":"Beta","Mode":"."}'
    claims = _restarts(tmp_path, "r80-period", text, ".", _r3916187)
    # Before R80: live unverified, both restarts VERIFIED.
    assert claims == ("COMPLETED_UNVERIFIED",) * 3, claims
    logged = (tmp_path / "one.jsonl").read_text()
    assert re.search(r'"contradicted_values": \[\[[^]]*"[0-9a-f]{64}"', logged)


# -- P1 #3: a restored marker is no string a write may ask for ----------------

LITERAL = rt._CONTRADICTED


def _run_mode(
    wal: Path, name: str, mode: str
) -> tuple[SimplexTransducer, dict[str, Any]]:
    fields = [("#m", "Mode", mode), ("#z", "Zone", "Copper7")]
    plan = {"fields": [{"selector": f[0], "name": f[1], "value": f[2]} for f in fields],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    commit = {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}
    tr = SimplexTransducer(
        _Agent([commit] + [{"type": "click"}] * 6),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )
    task = {
        **_task(name),
        "instruction": R69_MODE_ZONE.format(mode=mode, zone="Copper7"),
    }
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    tr.act(_screen(*[_input(f[0], f[1], "") for f in fields], save, text="Ref: Beta"),
           task)  # fmt: skip
    return tr, task


@pytest.mark.parametrize("mode", [LITERAL, f"{LITERAL}:{'ab' * 32}"])
def test_r80_a_restored_marker_never_meets_a_literal_write(
    tmp_path: Path, mode: str
) -> None:
    name = f"r80-literal-{len(mode)}"
    live, task = _run_mode(tmp_path / "wal.jsonl", name, mode)
    _r69_view(live, task, '{"ID":"A","Ref":"Beta","Mode":"."}', [("#m", "Mode", ".")])
    copy = tmp_path / "copy.jsonl"
    shutil.copy(tmp_path / "wal.jsonl", copy)
    cold = _cold(copy)
    final = json.dumps({"ID": "A", "Ref": "Beta", "Mode": mode, "Zone": "Copper7"})
    for tr in (live, cold):
        _r69_view(tr, task, final)
    claims = [_claim(tr, tr.get_state("r", name)) for tr in (live, cold)]
    # Before R80: live COMPLETED_UNVERIFIED, cold VERIFIED.
    assert claims == ["COMPLETED_UNVERIFIED"] * 2, claims


def test_r80_a_restored_marker_is_no_string() -> None:
    marker = rt._RestoredDigest()
    named = rt._RestoredDigest("ab")
    assert not isinstance(marker, str) and not isinstance(named, str)
    for literal in (LITERAL, f"{LITERAL}:ab", "", "ab"):
        assert marker != literal and named != literal and literal != named
    assert named == rt._RestoredDigest("ab") and named != rt._RestoredDigest("cd")
    assert hash(named) == hash(rt._RestoredDigest("ab"))
    assert not rt._value_is(marker, LITERAL) and not rt._value_is(
        named, f"{LITERAL}:ab"
    )
    assert not rt._all_are([("Mode", marker)], LITERAL)
    assert rt._echo_digest(rt.V3EpisodeState(), "mode", rt._TEXT, named, 1) == "ab"


# -- P1 #4: a shared pin never makes a child its parent's record --------------

SHARED_PIN_CHILD = (
    'Ref: Beta\n{"ID":"A","Title":"Parent","Owner":{"ID":"S","Mode":"Active",'
    '"Zone":"Copper7"}}'
)
SHARED_PIN_PARENT = (
    'Ref: Beta\n{"ID":"A","Mode":"Active","Zone":"Copper7","Owner":{"ID":"S",'
    '"Mode":"Inactive"}}'
)


@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r80_a_shared_pin_never_makes_a_child_the_record(via: str) -> None:
    # Before R80: VERIFIED and both writes read back on ``Owner``'s values.
    assert not _views(f"r80-child-{via}", [SHARED_PIN_CHILD], via)
    # Before R80: the child's ``Mode: Inactive`` blocked the parent's receipt.
    assert _views(f"r80-parent-{via}", [SHARED_PIN_PARENT], via)
    on = rt._on_pins(SHARED_PIN_PARENT, {"ref": "Beta"})
    assert '"S"' not in on and "Inactive" not in on and "Copper7" in on
    assert "Copper7" not in rt._on_pins(SHARED_PIN_CHILD, {"ref": "Beta"})


def test_r80_a_child_showing_the_pin_too_is_not_kept() -> None:
    text = (
        '{"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7","Owner":'
        '{"ID":"S","Ref":"Beta","Mode":"Inactive"}}'
    )
    on = rt._on_pins(text, {"ref": "Beta"})
    assert "Inactive" not in on and "Copper7" in on
    assert _views("r80-child-pin", [text], "screen")


# -- P1 #5: a strict read reads one record's own fields ------------------------

TWO_TOP = (
    '{"ID":"A","Ref":"Beta","Title":"Parent","Owner":{"ID":"S","Ref":"Beta",'
    '"Mode":"Active","Zone":"Copper7"}}\n{"ID":"B","Mode":"Active","Zone":"Copper7"}'
)
CURRENCY = [
    ("record", "record_identity", "Ref", "Beta"),
    ("write:currency", "write", "Default Currency", "EUR"),
]


def test_r80_a_strict_read_never_joins_two_records() -> None:
    # Before R80: True, the child picked, then Ref on A and writes on B.
    assert not _strict(TWO_TOP)
    assert not _views("r80-two-top", [TWO_TOP], "read_back")


def test_r80_labels_are_owned_on_the_record_without_its_children() -> None:
    p: dict[str, Any] = {"ID": "A", "Ref": "Beta", "Billing Currency": "EUR"}
    assert _strict(json.dumps(p), CURRENCY)
    # Before R80: False, ``Owner``'s ``Default Currency`` owning the label.
    p["Owner"] = {"ID": "S", "Default Currency": "USD"}
    assert _strict(json.dumps(p), CURRENCY)
    # The record's own field under that label still owns it.
    p["Default Currency"] = "USD"
    assert not _strict(json.dumps(p), CURRENCY)


# -- P1 #6, #7: a caller's data is redacted whatever it holds -----------------

SECRET = "93827164"


def _records_of(logged: str) -> list[dict[str, Any]]:
    return [json.loads(x) for x in logged.splitlines()]


def test_r80_a_caller_s_logged_digest_is_redacted(tmp_path: Path) -> None:
    raw = {"extra": rt.LoggedDigest(SECRET), "nested": [rt.LoggedDigest(f"x{SECRET}")]}
    logged = _commit_with(tmp_path, "r80-digest", SECRET, raw)
    states = {str(r["state"]).lower() for r in _records_of(logged)}
    assert {"intent", "pending_effect"} <= states, states
    # Before R80: the plaintext secret in both records.
    assert SECRET not in logged
    for r in _records_of(logged):
        assert r["action_summary"]["raw_action"]["extra"] == "vault://pw"


def test_r80_the_wal_s_own_digests_stay() -> None:
    vault = OpaqueCredentialVault({"pw": "0"})
    digest = rt.LoggedDigest("0a" * 32)
    assert vault.redact_values({"k": [digest, "x0"]}) == {"k": [digest, "xvault://pw"]}
    assert vault.redact({"k": digest}) == {"k": "vault://pwa" * 32}
    assert type(vault.redact(rt.LoggedDigest("ab"))) is str


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        ({"metadata": {93827164: "opaque"}}, SECRET),
        ({"metadata": {1.5: "opaque"}}, "1.5"),
        ({"metadata": {"inner": {93827164: {7: "x"}}}}, SECRET),
        ({"metadata": {None: "opaque"}}, "null"),
        ({"metadata": {"n": 93827164, "f": [1, 93827164.0]}}, SECRET),
    ],
)
def test_r80_a_key_is_redacted_as_json_writes_it(
    tmp_path: Path, raw: dict[str, Any], secret: str
) -> None:
    logged = _commit_with(tmp_path, f"r80-key-{abs(hash(secret))}", secret, raw)
    assert len(_records_of(logged)) >= 2
    # Before R80: ``"93827164": "opaque"`` in the WAL, the key an int when
    # redacted.
    assert secret not in logged, logged
    assert "vault://pw" in logged


def test_r80_redact_reads_keys_as_json_does() -> None:
    vault = OpaqueCredentialVault({"pw": SECRET})
    out = vault.redact({93827164: 1, 2: {93827164.5: SECRET}, False: 3})
    assert out == {"vault://pw": 1, "2": {"vault://pw.5": "vault://pw"}, "false": 3}
    assert vault.redact({"n": 7, "m": 93827164}) == {"n": 7, "m": "vault://pw"}
    # The WAL's own rows keep their numbers and keys.
    assert vault.redact_values({93827164: [93827164]}) == {93827164: [93827164]}


# -- P2 #8: an archived identity never parts the live record from its pin -----

LIVE = 'Ref: Beta\n{"ID":"A","Mode":"Active","Zone":"Copper7"}'
ARCHIVED = LIVE + '\nHistory:\n  {"Ref":"Old"}'


@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r80_an_archived_identity_never_parts_the_pin(via: str) -> None:
    assert rt._shows_pins(LIVE, {"ref": "Beta"})
    # Before R80: no record showed the pins, ``Ref: Beta`` read as a record.
    assert rt._shows_pins(ARCHIVED, {"ref": "Beta"})
    assert "Copper7" in rt._on_pins(ARCHIVED, {"ref": "Beta"})
    assert _views(f"r80-archived-{via}", [ARCHIVED], via)
    plain = LIVE + "\nHistory:\n  Ref: Old"
    assert _views(f"r80-archived-plain-{via}", [plain], via)


BALANCE = (
    "Open the record with Ref 'Beta', set Previous Balance to '5' and Zone to"
    " 'Copper7', then save."
)


@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r80_a_requested_history_field_stays_beside_archived_rows(via: str) -> None:
    text = (
        'Ref: Beta\n{"ID":"A","Previous Balance":"5","Zone":"Copper7",'
        '"Owner":{"ID":"S"}}\nHistory:\n  {"Ref":"Old"}'
    )
    fields = [("#p", "Previous Balance", "5"), ("#z", "Zone", "Copper7")]
    assert _views(f"r80-balance-{via}", [text], via, BALANCE, fields)
    on = rt._on_pins(text, {"ref": "Beta"})
    assert "Previous Balance" in on and '"S"' not in on


# -- P2 #9: a look-up yields its candidates one by one ------------------------


class _Counted(list):  # type: ignore[type-arg]
    """A view counting each candidate read out of it."""

    reads = [0]

    def __getitem__(self, i: Any) -> Any:
        _Counted.reads[0] += 1
        return super().__getitem__(i)

    def __iter__(self) -> Any:
        for c in super().__iter__():
            _Counted.reads[0] += 1
            yield c


def _partner_visits(monkeypatch: pytest.MonkeyPatch, n: int) -> tuple[int, int]:
    """Candidates read out of each :class:`rt._Index` view inside
    :func:`rt._disprove`, and its ``_meet`` calls, disproving ``n`` wrapped
    rows under a shared pin."""
    tr, state, _t = _r69_run(f"r80-lazy-{n}", MODE_ZONE, FIELDS)
    rows = [f'{{"wrap{i}":{{"ID":"S","Mode":"Active","Zone":"Copper7"}}}}'
            for i in range(n)]  # fmt: skip
    tr._v3.mark_read_back(state, "Ref: Beta\n" + "\n".join(rows))
    assert all(w.read_back for w in tr._v3.ep(state).writes)
    then = "Ref: Beta\n" + "\n".join(r.replace("Active", "Inactive") for r in rows)
    meets, inside = [0], [False]
    init, meet, disprove = rt._Index.__init__, rt._meet, rt._disprove

    def counted_init(self: Any, view: Any) -> None:
        init(self, view)
        if inside[0]:
            self.view = _Counted(view)

    def counted_meet(a: Any, b: Any) -> Any:
        meets[0] += inside[0]
        return meet(a, b)

    def scoped(*a: Any, **k: Any) -> Any:
        inside[0] = True
        try:
            return disprove(*a, **k)
        finally:
            inside[0] = False

    monkeypatch.setattr(rt._Index, "__init__", counted_init)
    monkeypatch.setattr(rt, "_meet", counted_meet)
    monkeypatch.setattr(rt, "_disprove", scoped)
    _Counted.reads[0] = 0
    try:
        tr._v3.mark_read_back(state, then)
    finally:
        monkeypatch.undo()
    return _Counted.reads[0], meets[0]


def test_r80_a_look_up_yields_one_by_one(monkeypatch: pytest.MonkeyPatch) -> None:
    got = [_partner_visits(monkeypatch, n) for n in (16, 32, 64)]
    # Before R80: 256 / 1,024 / 4,096 candidates for 16 / 32 / 64 meets.
    for n, (yielded, meets) in zip((16, 32, 64), got):
        assert meets <= 2 * n and yielded <= 2 * n, (n, yielded, meets)
    # Since R82 no candidate is read nor met one by one: the keys' places
    # are stepped together (:meth:`rt._Index.meets_any`).
    assert got == [(0, 0)] * 3, got


def test_r80_partners_are_lazy_and_in_view_order() -> None:
    view = [{"id": frozenset({f"R{i % 3}"})} for i in range(9)] + [
        {"key": frozenset("K")}
    ]
    index = rt._Index(view)
    assert index.partners({"id": frozenset({"R1"})}) == [
        view[1],
        view[4],
        view[7],
        view[9],
    ]
    assert index.partners({"id": frozenset({"R0", "R2"})}) == [
        c for i, c in enumerate(view) if i % 3 != 1
    ]
    it = index.each({"id": frozenset({"R1"})})
    assert next(it) is view[1] and iter(it) is it


# -- P2 #10: shared text is one part of each record ---------------------------


def _chars(monkeypatch: pytest.MonkeyPatch, fn: Any) -> int:
    total = [0]
    joined = tf._joined

    def counted(*a: Any) -> str:
        out = joined(*a)
        total[0] += len(out)
        return out

    monkeypatch.setattr(tf, "_joined", counted)
    try:
        fn()
    finally:
        monkeypatch.undo()
    return total[0]


def _parts_chars(text: str) -> int:
    seen: set[int] = set()
    total = 0
    for parts in tf.current_record_parts(text):
        for p in parts:
            if id(p) not in seen:
                seen.add(id(p))
                total += len(p)
    return total


def _strict_rows(n: int) -> str:
    rows = []
    for i in range(n):
        rows.append(f"Seen by: clerk{i}")
        rows.append(f'{{"ID":"R{i}","Ref":"Beta","Mode":"Active","Zone":"Copper7"}}')
    return "\n".join(rows)


def _heading_rows(n: int) -> str:
    clerks = [f"  Seen by: clerk{i}" for i in range(n)]
    rows = [f'  {{"ID":"R{i}","Mode":"Active"}}' for i in range(n)]
    return "\n".join(["Ref: Beta", "Results:", *clerks, *rows])


def _envelope(n: int) -> str:
    env: dict[str, Any] = {"Notice": "x" * (16 * n)}
    env.update({f"r{i}": {"ID": f"R{i}", "Mode": "Active"} for i in range(n)})
    return json.dumps(env)


def _ratios(counts: list[int]) -> list[float]:
    return [b / a for a, b in zip(counts, counts[1:])]


def test_r80_a_strict_read_reads_shared_text_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(n: int) -> int:
        text = _strict_rows(n)
        return _chars(monkeypatch, lambda: _strict(text))

    assert _strict(_strict_rows(4))
    counts = [run(n) for n in (16, 32, 64)]
    # Before R80: the shared lines joined into every record (~4x a doubling).
    assert all(r <= 2.3 for r in _ratios(counts)), counts


@pytest.mark.parametrize(
    "make", [_heading_rows, _envelope], ids=["heading", "envelope"]
)
def test_r80_record_parts_share_what_records_share(make: Any) -> None:
    counts = [_parts_chars(make(n)) for n in (16, 32, 64)]
    # Before R80: each record's own part held every shared line or field.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert len(tf.current_record_parts(make(4))) == 4


PARTS_CASES = [
    'Ref: Beta\nResults:\n  Seen by: x\n  {"ID":"A","Mode":"Active","Zone":"Copper7"}\n'
    '  {"ID":"B","Mode":"Inactive"}',
    'Ref: Beta\nResults:\n  Zone: Copper7\n  {"ID":"A","Mode":"Active"}\n'
    '  {"ID":"B","Mode":"Active"}',
    'Ref: Beta\nHistory:\n  Mode: Old\n  {"ID":"A","Mode":"Active","Zone":"Copper7"}\n'
    '{"ID":"B","Mode":"Active"}',
    '{"Ref":"Beta","Notice":"n","a":{"ID":"A","Mode":"Active","Zone":"Copper7"},'
    '"b":{"ID":"B","Mode":"Inactive"}}',
    '{"Notice":"n","Zone":"Copper7","a":{"ID":"A","Ref":"Beta","Mode":"Active"},'
    '"b":{"ID":"B","Ref":"Beta","Mode":"Active"}}',
    '{"ID":"E","Ref":"Beta","a":{"ID":"A","Mode":"Active","Zone":"Copper7"},'
    '"b":{"ID":"B","Mode":"Active"}}',
    '{"Notice":"n","g":{"Note":"x","a":{"ID":"A","Ref":"Beta","Mode":"Active",'
    '"Zone":"Copper7"},"b":{"ID":"B","Ref":"Beta"}}}',
]  # fmt: skip


@pytest.mark.parametrize("text", PARTS_CASES)
def test_r80_parts_read_as_the_whole_record(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """Each record read from its parts is read as the joined record was:
    every write read back, contradicted and on the same records alike."""

    def state_after(joined: bool) -> list[tuple[Any, ...]]:
        if joined:
            monkeypatch.setattr(
                rt,
                "current_record_parts",
                lambda t, keep=(): [(r,) for r in tf.current_records(t, keep)],
            )
        try:
            tr, state, _t = _r69_run(f"r80-parts-{joined}-{abs(hash(text))}", MODE_ZONE,
                                     FIELDS)  # fmt: skip
            tr._v3.ep(state).record_salt = SALT
            tr._v3.mark_read_back(state, text)
            return [
                (w.read_back, w.contradicted, w.record) for w in tr._v3.ep(state).writes
            ]
        finally:
            monkeypatch.undo()

    assert state_after(False) == state_after(True)


# -- P2 #11: a phrase is found by one pass over the tokens --------------------


def test_r80_a_repeated_phrase_is_scanned_once() -> None:
    best = min(
        _timed(
            lambda: _evidence.occurrences("a " * 2048 + "b", "a " * 4096, kind="text")
        )
        for _ in range(5)
    )
    assert _evidence.occurrences("a " * 2048 + "b", "a " * 4096, kind="text") == 0
    assert best < 0.05, best  # 1.1 s at 2,048 before R80
    times = [
        min(_timed(lambda n=n: _evidence._spans("a " * n + "b", "a " * (2 * n)))
            for _ in range(3))
        for n in (1024, 2048, 4096)
    ]  # fmt: skip
    assert times[2] < 8 * times[0] + 0.01, times


def _timed(fn: Any) -> float:
    start = time.perf_counter()
    fn()
    return time.perf_counter() - start


PHRASE_CASES = [
    ("a a", "a a a a"),
    ("a b", "a a b a b"),
    ("a a b", "a a a b a a b"),
    ("ab ab ab c", "ab ab ab ab c ab ab ab c"),
    ("x y", "(x y) x  y\tx\ny"),
    ("x y", "ax y x yb x y-z x y"),
    ("İşlendi kayıt", "işlendi KAYIT, İŞLENDİ kayit"),
    ("straße weg", "STRASSE WEG straße WEG"),
    ("σ ς", "Σ Σ ς σ"),
    ("long a", "ſong A long a"),
    ("12 30", "12 30 1,12 30:5 12 30"),
    ("a b", "a b a b"),
    ("ada quill", "x ADA  quill y"),
    ("a", "a a a"),
]


@pytest.mark.parametrize(("value", "text"), PHRASE_CASES)
def test_r80_phrase_spans_match_re(value: str, text: str) -> None:
    pattern = re.compile(
        r"\s+".join(re.escape(p) for p in value.split()), re.IGNORECASE
    )
    want = [
        m.span()
        for m in (pattern.match(text, i) for i in range(len(text)))
        if m and _evidence._left_ok(text, m.start())
        and _evidence._right_ok(text, m.end())
    ]  # fmt: skip
    assert _evidence._spans(value, text) == want
    from openadapt_types import evidence as shared

    assert shared._spans(value, text) == want
