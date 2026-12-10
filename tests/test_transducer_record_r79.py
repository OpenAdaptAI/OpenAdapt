"""A WAL's salts and digests are never redacted, a value saying nothing
echoes nothing across restarts, the shared matcher ignores case as
:mod:`re` does, a caller's own keys are redacted, every value shown is
digested, a child never vetoes its parent's write, a requested history
field survives a child beside it, and indexes, read-backs and token scans
stay linear (Codex R79).

A salt or digest the WAL logs is random or SHA-256 hex and holds no secret,
so a vault never redacts it (``0`` in a salt used to diverge restored and
live digests); one not shaped as one fails closed on restore. ``.`` is
digested as nothing, as it echoes nothing live. ``İ`` is ``i`` when case is
ignored, as :mod:`re` reads it. A ``raw_action`` is the caller's: its keys
are redacted too, while the WAL's own keys stay. A restored marker is told
by its type (:class:`~openadapt.transducer_v3_runtime._RestoredDigest`),
never by what its text starts with. A sub-entity's field never stands
against the record's write, in the strict evaluator or on a screen. The
record the pins are on is kept from the text as shown, so ``Previous
Balance`` stays though ``Owner`` beside it is gone. A sparse key keeps no
complement, a record's shared text is read once, and a token scan compares
a value only where a token starts.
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
    _Agent,
    _claim,
    _input,
    _r69_run,
    _r69_view,
    _screen,
    _task,
)
from test_transducer_record_identity import _form, _plan
from test_transducer_record_r75 import FIELDS, MODE_ZONE, _views
from test_transducer_record_r78 import _cold, _restarts, _rewrite, _run, _strict

from openadapt import _evidence
from openadapt import transducer_fields as tf
from openadapt import transducer_v3_runtime as rt
from openadapt.simplex_transducer import (
    OpaqueCredentialVault,
    SimplexTransducer,
    SupervisorConfig,
    WriteAheadSagaLog,
)

# -- P1 #1: a salt or digest is never redacted --------------------------------

R71_PROMPT = (
    "Open the record with Ref 'Beta' and set Mode to 'Active' and set Flag to"
    " 'Copper7'. Save it."
)


def _two_commits(
    tmp_path: Path, name: str, final: str, secret: str, edit: Any = None
) -> tuple[str, str, str]:
    """Verify Mode and Flag on ``ID: A`` (commit 1), save Zone (commit 2),
    restart (the WAL edited by ``edit``), then show ``final``: the live and
    cold claims, and the WAL as logged."""
    task = {**_task(name), "instruction": R71_PROMPT}
    wal = tmp_path / "wal.jsonl"
    first = _plan(("#m", "Mode", "Active"), ("#f", "Flag", "Copper7"))
    live = SimplexTransducer(
        _Agent([first, {"type": "done"}, _plan(("#z", "Zone", "North7"))]
               + [{"type": "click"}] * 3),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )  # fmt: skip
    live.vault = OpaqueCredentialVault({"pw": secret})
    live.act(_form("Ref: Beta", _input("#m", "Mode"), _input("#f", "Flag")), task)
    live.act(_form("ID: A | Ref: Beta | Mode: Active | Flag: Copper7"), task)
    assert live.wal.is_commit_verified("r", name, 1)
    live.act(_form("ID: A | Ref: Beta", _input("#z", "Zone")), task)
    copy = tmp_path / "copy.jsonl"
    shutil.copy(wal, copy)
    if edit is not None:
        _rewrite(copy, edit)
    cold = SimplexTransducer(
        _Agent([{"type": "click"}] * 3),
        pinned={"ref": "Beta"},
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        wal=WriteAheadSagaLog(copy),
    )
    cold.vault = OpaqueCredentialVault({"pw": secret})
    logged = copy.read_text()
    live.act(_form(final), task)
    cold.act(_form(final), task)
    restored = cold.get_state("r", name)
    assert restored.loaded_from_cold_wal
    return _claim(live, live.get_state("r", name)), _claim(cold, restored), logged


SALT = "0a" * 16  # a salt holding the vault's secret ``0``


@pytest.mark.parametrize(
    ("final", "verified"),
    [
        ("ID: B | Ref: Beta | Mode: Active | Zone: North7", False),
        ("ID: A | Ref: Beta | Mode: Active | Zone: North7", True),
    ],
)
def test_r79_a_vault_never_redacts_a_salt_or_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, final: str, verified: bool
) -> None:
    monkeypatch.setattr(rt.secrets, "token_hex", lambda n: "0a" * n)
    name = f"r79-salt-{verified}"
    live, cold, logged = _two_commits(tmp_path, name, final, "0")
    # Before R79: cold VERIFIED on ``ID: B``, its salt logged redacted.
    want = "VERIFIED" if verified else "COMPLETED_UNVERIFIED"
    assert live == cold == want, (live, cold)
    assert f'"write_record_salt": "{SALT}"' in logged
    digests = re.findall(r'"([0-9a-f]{64})"', logged)
    assert digests and "vault://" not in "".join(digests)
    assert not re.search(r'"[0-9a-f]*vault://pw[0-9a-f]*"', logged)


def test_r79_a_redacted_salt_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A WAL whose salt a vault redacted (as R78 logged it) compares as no
    salt this run computes: the writes it logged are contradicted, never
    verified, on ``ID: A`` as on ``ID: B``."""
    monkeypatch.setattr(rt.secrets, "token_hex", lambda n: "0a" * n)

    def redact(obj: Any) -> Any:
        return json.loads(
            json.dumps(obj).replace(SALT, SALT.replace("0", "vault://pw"))
        )

    for final in ("ID: A | Ref: Beta | Mode: Active | Zone: North7",
                  "ID: B | Ref: Beta | Mode: Active | Zone: North7"):  # fmt: skip
        _live, cold, _logged = _two_commits(
            tmp_path, f"r79-broken-{final[4]}", final, "0", redact
        )
        assert cold != "VERIFIED", final


def test_r79_a_digest_not_shaped_as_one_contradicts_its_write() -> None:
    ok, bad = "ab" * 32, "ab" * 31 + "vault://pw"
    for payload, broken in [
        ([[{ok: [ok]}]], False),
        ([[{ok: [bad]}]], True),
        ([[{bad: [ok]}]], True),
        ([{"id": [bad]}], True),  # an older WAL's one list of candidates
        ({"id": ["A"]}, False),  # an older one's plain map holds no digest
    ]:
        w = rt.SavedWrite("input|mode", "Active", 1, confirmed=True, read_back=True)
        row = [1, "input|mode", "", "", "", payload]
        rt._restored_records([w], [{"write_records": [row], "write_record_salt": SALT}],
                             SALT)  # fmt: skip
        assert w.contradicted is broken and w.read_back is not broken, payload
    w = rt.SavedWrite("input|mode", "Active", 1, read_back=True)
    row = [1, "input|mode", "", "", "", [[{ok: [ok]}]]]
    summary = {"write_records": [row], "write_record_salt": "vault://pw" + SALT[10:]}
    assert rt._restored_records([w], [summary], SALT) is None
    assert w.contradicted and not w.read_back and w.record == []


def test_r79_a_logged_digest_passes_any_vault() -> None:
    vault = OpaqueCredentialVault({"pw": "0"})
    digest = rt.LoggedDigest("0a" * 32)
    # The WAL's own rows alone (R80): a caller's digest is redacted.
    out = vault.redact_values({digest: [digest, "x0"], "k": digest})
    assert out == {digest: [digest, "xvault://pw"], "k": digest}
    assert vault.redact_values([digest, "0"]) == [digest, "vault://pw"]


# -- P1 #2: a period says nothing, live or restored ---------------------------


def test_r79_a_period_is_digested_as_nothing(tmp_path: Path) -> None:
    ep = rt.V3EpisodeState()
    for v in (".", "..", " . ", ""):
        assert rt._echo_digest(ep, "mode", rt._TEXT, v, 1) == ""
        assert rt._echo_digest(ep, "mode", "#m", v, 1) == ""
    assert rt._echo_digest(ep, "mode", rt._TEXT, "Inactive.", 1)
    text = '{"ID":"A","Ref":"Beta","Mode":"."}'
    claims = _restarts(tmp_path, "r79-period", text, ".")
    # Before R79: live unverified, both restarts VERIFIED.
    assert claims == ("COMPLETED_UNVERIFIED",) * 3, claims


# -- P1 #3, P2 #10: the shared matcher ----------------------------------------

UNICODE_CASES = [
    ("işlendi", "İşlendi"),
    ("İşlendi", "işlendi"),
    ("ılık", "ILIK"),
    ("strasse", "STRAßE"),
    ("straße", "STRASSE"),
    ("ß", "ẞ"),
    ("long", "ſong"),
    ("σ", "Σ ς"),
    ("µg", "μG"),
    ("kelvin", "Kelvin"),
    ("ﬅ", "ﬆ"),
    ("θ", "ϑ Θ"),
    ("ada quill", "x ADA  quill y"),
]


@pytest.mark.parametrize(("value", "text"), UNICODE_CASES)
def test_r79_case_is_ignored_as_re_ignores_it(value: str, text: str) -> None:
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


def test_r79_a_dotted_capital_i_is_already_there() -> None:
    from openadapt_types import evidence as shared

    for ev in (_evidence, shared):
        # Before R79: MATCH, ``İ`` read as no ``i``.
        assert (
            ev.phrase_affirmed("İşlendi", "işlendi", "işlendi") is ev.Verdict.AMBIGUOUS
        )
        assert ev.occurrences("işlendi", "İŞLENDİ", kind="text") == 1


def test_r79_case_groups_are_re_s_own() -> None:
    casefix = pytest.importorskip("re._casefix")
    groups: dict[int, frozenset[int]] = {}
    for lo, others in casefix._EXTRA_CASES.items():
        groups[lo] = frozenset((lo, *others))
    ours = {frozenset(map(ord, g)) for g in _evidence._CASE_GROUPS}
    assert ours == set(groups.values())


def _scan(monkeypatch: pytest.MonkeyPatch, value: str, text: str) -> tuple[int, int]:
    """How many places ``_spans`` compares the value at, and its count."""
    calls = [0]
    left = _evidence._left_ok

    def counted(t: str, start: int) -> bool:
        calls[0] += 1
        return left(t, start)

    monkeypatch.setattr(_evidence, "_left_ok", counted)
    try:
        n = _evidence.occurrences(value, text, kind="text")
    finally:
        monkeypatch.undo()
    return calls[0], n


def test_r79_a_run_of_letters_is_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    for n in (128, 256, 512, 2048):
        # Before R79: 16,512 / 65,792 / 262,656 comparisons at 128/256/512.
        assert _scan(monkeypatch, "a" * n + "b", "a" * (2 * n)) == (0, 0)
        # One place a token starts, its right edge inside the run.
        assert _scan(monkeypatch, "a" * n, "a" * (2 * n)) == (1, 0)
        assert _scan(monkeypatch, "a" * n, "a" * n) == (1, 1)
    spaced = [_scan(monkeypatch, "a b", " ".join("a" * n))[0] for n in (64, 128, 256)]
    # One place for each token, never more (R80: each run but the last).
    assert spaced == [63, 127, 255]
    best = min(
        _timed(lambda: _evidence.occurrences("a" * 2048 + "b", "a" * 4096, kind="text"))
        for _ in range(5)
    )
    assert best < 0.005, best  # 135 ms before R79


def _timed(fn: Any) -> float:
    start = time.perf_counter()
    fn()
    return time.perf_counter() - start


# -- P1 #4: a caller's own keys are redacted, the WAL's are not ----------------

CANARY = "syntheticr79keycanary"


def _commit_with(tmp_path: Path, name: str, secret: str, raw: dict[str, Any]) -> str:
    plan = {"fields": [{"selector": f[0], "name": f[1], "value": f[2]} for f in FIELDS],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    commit = {"type": "fill_form", "is_commit": True,
              "raw_action": {"form_plan": plan, **raw}}  # fmt: skip
    wal = tmp_path / f"{name}.jsonl"
    tr = SimplexTransducer(
        _Agent([commit] + [{"type": "click"}] * 4),
        pinned={"ref": "Beta"},
        wal=WriteAheadSagaLog(wal),
    )
    tr.vault = OpaqueCredentialVault({"pw": secret})
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    task = {**_task(name), "instruction": MODE_ZONE}
    tr.act(_screen(*[_input(f[0], f[1], "") for f in FIELDS], save, text="Ref: Beta"),
           task)  # fmt: skip
    return wal.read_text()


def test_r79_a_raw_action_key_is_redacted(tmp_path: Path) -> None:
    raw = {"metadata": {CANARY: CANARY, "note": f"x {CANARY}"}, CANARY: "y"}
    logged = _commit_with(tmp_path, "r79-key", CANARY, raw)
    states = {json.loads(x)["state"] for x in logged.splitlines()}
    assert {"intent", "pending_effect"} <= {str(s).lower() for s in states}, states
    # Before R79: the plaintext key beside ``vault://pw`` in both records.
    assert CANARY not in logged
    assert '"vault://pw": "vault://pw"' in logged


def test_r79_the_wal_s_own_keys_stay(tmp_path: Path) -> None:
    logged = _commit_with(
        tmp_path, "r79-schema", "contradicted", {"contradicted": "contradicted"}
    )
    for line in logged.splitlines():
        summary = json.loads(line)["action_summary"]
        assert {"contradicted_fields", "contradicted_values", "raw_action"} <= set(
            summary
        )
        assert "contradicted" not in summary["raw_action"]


# -- P1 #5: every value shown is digested --------------------------------------


def test_r79_a_value_shown_with_the_marker_s_text_is_digested(tmp_path: Path) -> None:
    name = "r79-prefix"
    live, task = _run(tmp_path / "wal.jsonl", name)
    shown = f"{rt._CONTRADICTED}:synthetic-observed-value"
    _r69_view(live, task, json.dumps({"ID": "A", "Ref": "Beta", "Mode": shown}),
              [("#m", "Mode", shown)])  # fmt: skip
    logged = (tmp_path / "wal.jsonl").read_text()
    # Before R79: the literal written into ``contradicted_values``.
    assert "synthetic-observed-value" not in logged
    ep = live._v3.ep(live.get_state("r", name))
    want = rt._ECHO_TAG + rt._identity_digest(
        ep.record_salt, rt._CONTRADICTED, rt._squash(shown)
    )
    assert want in logged
    assert rt._echo_digest(ep, "mode", rt._TEXT, shown, 1) == want
    restored = rt._RestoredDigest("ab")
    assert rt._echo_digest(ep, "mode", rt._TEXT, restored, 1) == "ab"
    assert not rt._echoes(shown, restored) and not rt._echoes(restored, shown)
    assert rt._echoes(restored, rt._RestoredDigest("ab"))
    cold = _cold(tmp_path / "wal.jsonl")
    final = '{"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}'
    _r69_view(live, task, final)
    _r69_view(cold, task, final)
    assert _claim(live, live.get_state("r", name)) == _claim(
        cold, cold.get_state("r", name)
    )


# -- P2 #6: a child's field never vetoes its parent's write --------------------

CHILD_SAYS_OTHER = (
    '{"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7",'
    '"Owner":{"ID":"S","Mode":"Inactive"}}'
)


@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r79_a_child_s_field_never_vetoes_the_parent(via: str) -> None:
    # Before R79: the strict evaluator and the screen receipt failed.
    assert _strict(CHILD_SAYS_OTHER)
    assert _views(f"r79-veto-{via}", [CHILD_SAYS_OTHER], via)
    # The parent's own field showing another value still stands against it.
    other = CHILD_SAYS_OTHER.replace('"Mode":"Active"', '"Mode":"Inactive"', 1)
    assert not _strict(other)
    assert not _views(f"r79-veto-own-{via}", [other], via)


# -- P2 #7: a requested history field stays beside a child ---------------------

BALANCE = (
    "Open the record with Ref 'Beta', set Previous Balance to '5' and Zone to"
    " 'Copper7', then save."
)
BALANCE_FIELDS = [("#p", "Previous Balance", "5"), ("#z", "Zone", "Copper7")]


@pytest.mark.parametrize("owner", ["", ',"Owner":{"ID":"S"}'])
@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r79_a_child_never_hides_a_requested_history_field(
    owner: str, via: str
) -> None:
    text = f'{{"ID":"A","Ref":"Beta","Previous Balance":"5","Zone":"Copper7"{owner}}}'
    # Before R79: verified alone, never with ``Owner`` beside it.
    assert _views(f"r79-balance-{via}-{bool(owner)}", [text], via, BALANCE,
                  BALANCE_FIELDS)  # fmt: skip
    on = rt._on_pins(text, {"ref": "Beta"})
    assert "Previous Balance" in on and '"S"' not in on
    if owner:
        # A history row still never comes back with the record kept.
        history = text + '\nHistory:\n  {"ID":"archived","Zone":"x"}'
        on = rt._on_pins(history, {"ref": "Beta"})
        assert "Previous Balance" in on and '"archived"' not in on


# -- P2 #8: a sparse key keeps no complement -----------------------------------


def _index_entries(n: int) -> tuple[int, int]:
    """Entries an index keeps of who shows each key (its runs: R81 keeps no
    complement at all) after every row of ``n``, each naming itself by a key
    of its own (a wrapper's path), looks itself up, and the ``(row, key)``
    entries the view holds."""
    view = [{f"w{i}.id": frozenset({f"R{i}"})} for i in range(n)]
    index = rt._Index(view)
    for c in view:
        assert index.partners(c) == [
            x for x in view if next(iter(x)) not in c or x is c
        ]
    return sum(len(v) for v in index.runs.values()), n


def test_r79_a_sparse_key_keeps_no_complement() -> None:
    # Before R79: 240 / 992 / 4,032 (n * (n - 1)).
    for n in (16, 32, 64):
        kept, entries = _index_entries(n)
        assert kept <= entries, (n, kept)
    # A key most rows show keeps the few that miss it, never more than show it.
    view = [{"id": frozenset({f"R{i}"})} for i in range(6)] + [{"key": frozenset("K")}]
    index = rt._Index(view)
    assert index.partners({"id": frozenset({"R2"})}) == [view[2], view[6]]
    assert sum(len(v) for v in index.runs.values()) == 2


# -- P2 #9: shared text is read once in a full read-back ------------------------


def _read_back_joined(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    rows = []
    for i in range(n):
        rows.append(f'{{"ID":"R{i}","Ref":"Beta","Mode":"Active","Zone":"Copper7"}}')
        rows.append(f"Seen by: clerk{i}")
    tr, state, _t = _r69_run(f"r79-joined-{n}", MODE_ZONE, FIELDS)
    total = [0]
    joined = tf._joined

    def counted(*a: Any) -> str:
        out = joined(*a)
        total[0] += len(out)
        return out

    monkeypatch.setattr(tf, "_joined", counted)
    try:
        tr._v3.mark_read_back(state, "\n".join(rows))
    finally:
        monkeypatch.undo()
    assert all(w.read_back for w in tr._v3.ep(state).writes)
    return total[0]


def test_r79_a_read_back_reads_shared_text_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Before R79: 24,715 / 86,347 / 323,927 at 32 / 64 / 128 records.
    counts = [_read_back_joined(monkeypatch, n) for n in (32, 64, 128)]
    assert counts[1] <= 2.2 * counts[0] and counts[2] <= 2.2 * counts[1], counts


SHARED_CASES = [
    'Ref: Beta\n{"ID":"A","Mode":"Active"}\n{"ID":"B","Zone":"Copper7"}',
    'Ref: Beta\nMode: Inactive\n{"ID":"A","Mode":"Active","Zone":"Copper7"}\n'
    '{"ID":"B","Mode":"Active"}',
    'Ref: Beta\nZone: Copper7\n{"ID":"A","Mode":"Active"}\n{"ID":"B","Mode":"Active"}',
    'Ref: Beta\n{"ID":"A","Mode":"Active","Zone":"Copper7"}\nSeen by: x\n'
    '{"ID":"B","Mode":"Inactive"}',
    '{"ID":"A","Ref":"Beta","Mode":"Active"}\nZone: Copper7\n{"ID":"B","Ref":"Beta"}',
    'Ref: Beta\nResults:\n  {"ID":"A","Mode":"Active"}\n  {"ID":"B","Zone":"Copper7"}',
    'Ref: Beta\n{"ID":"A","Mode":"Active","Zone":"Copper7"}\n'
    '{"ID":"B","Mode":"Active","Zone":"Copper7"}\nID: Z',
]  # fmt: skip


@pytest.mark.parametrize("before", ["", '{"ID":"A","Ref":"Beta","Mode":"Active"}'])
@pytest.mark.parametrize("text", SHARED_CASES)
def test_r79_parts_read_as_the_whole_record(
    monkeypatch: pytest.MonkeyPatch, text: str, before: str
) -> None:
    """Each record read from its parts (the shared text and its own) is read
    as the joined record was, after an earlier read-back or none: every
    write read back, contradicted and on the same records alike."""

    def state_after(joined: bool) -> list[tuple[Any, ...]]:
        if joined:
            monkeypatch.setattr(
                rt,
                "current_record_parts",
                lambda t, keep=(): [(r,) for r in tf.current_records(t, keep)],
            )
        try:
            tr, state, _t = _r69_run(f"r79-parts-{joined}-{hash(text + before)}", MODE_ZONE,
                                     FIELDS)  # fmt: skip
            tr._v3.ep(state).record_salt = SALT  # digests compare across runs
            if before:
                tr._v3.mark_read_back(state, before)
            tr._v3.mark_read_back(state, text)
            return [
                (w.read_back, w.contradicted, w.record) for w in tr._v3.ep(state).writes
            ]
        finally:
            monkeypatch.undo()

    assert state_after(False) == state_after(True)
