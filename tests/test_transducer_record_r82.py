"""A second restart never makes two views one, a WAL row or marker not
shaped as logged fails closed, history never proves a current write, a
fallback label proves a record only as one label, and look-ups, record
parts, pin checks and the one-word evidence match stay linear (Codex R82).

Each view a WAL logged restores as its own, by its signed value
(:func:`~openadapt.transducer_v3_runtime._restored_views`), so a control a
restart restored (``-3``) and text a later view showed (``3``) never
restore as one. A ``write_records`` row whose commit or control is not as
logged (``null``) leaves every write contradicted, and a member of
``contradicted_values`` not shaped as one fails closed, never dropped.
Sibling rows a history heading holds stay history. A fallback label proves
a record only when that one label is shown on it and contradicted on none
of its parts. And a look-up two keys jointly exclude, an envelope naming no
child identity, an indented sibling line, a long shared heading and a
punctuation run read in time linear in the text.
"""

from __future__ import annotations

import json
import random
import re
import shutil
import time
from pathlib import Path
from typing import Any

import pytest
from test_transducer_fresh_view import _claim, _r69_view
from test_transducer_record_r75 import _views
from test_transducer_record_r78 import FINAL, _cold, _rewrite, _run, _strict, _walk
from test_transducer_record_r79 import _two_commits
from test_transducer_record_r80 import CURRENCY, ON_B, _parts_chars, _ratios
from test_transducer_record_r81 import _pin_chars
from test_transducer_record_r81 import (
    test_r81_shared_parts_read_as_the_whole_record as _reads_as_whole,
)

from openadapt import _evidence
from openadapt import transducer_fields as tf
from openadapt import transducer_v3_runtime as rt

ID_A = '{"ID":"A","Ref":"Beta"}'

# -- P1 #1: a second restart never makes two views one ------------------------


def test_r82_a_second_restart_keeps_views_apart(tmp_path: Path) -> None:
    name = "r82-views"
    live, task = _run(tmp_path / "wal.jsonl", name)
    _r69_view(live, task, ID_A, [("#m", "Mode", "Inactive")])  # view 2
    one = tmp_path / "one.jsonl"
    shutil.copy(tmp_path / "wal.jsonl", one)
    first = _cold(one)
    for _ in range(2):
        _r69_view(first, task, ID_A)
    _r69_view(first, task, "Ref: Beta\nID: A\nMode: Inactive")  # view 3
    two = tmp_path / "two.jsonl"
    shutil.copy(one, two)
    second = _cold(two)
    for tr in (live, first, second):
        _r69_view(tr, task, FINAL)
    claims = [_claim(tr, tr.get_state("r", name)) for tr in (live, first, second)]
    # Before R82: the second restart VERIFIED, ``-3`` and ``3`` both ``-4``.
    assert claims == ["COMPLETED_UNVERIFIED"] * 3, claims


def test_r82_restored_views_are_injective() -> None:
    logged = [-7, -3, -1, 0, 1, 3, 7, 3, -3]
    got = rt._restored_views(logged)
    assert set(got) == set(logged) and len(set(got.values())) == len(got)
    assert all(v < 0 for v in got.values())


# -- P1 #2: a row whose commit or control is null fails closed ---------------


@pytest.mark.parametrize("at", [3, 0, 1], ids=["selector", "commit", "field"])
def test_r82_a_null_locator_fails_closed(tmp_path: Path, at: int) -> None:
    def fix(d: dict[str, Any]) -> dict[str, Any]:
        rows = d.get("write_records")
        if not isinstance(rows, list):
            return d
        return {**d, "write_records": [[*r[:at], None, *r[at + 1 :]] for r in rows]}

    live, cold, _ = _two_commits(
        tmp_path, f"r82-null-{at}", ON_B, "zz-unused", lambda o: _walk(o, fix)
    )
    # Before R82: cold VERIFIED on ``ID: B``, ``"None"`` matching no write.
    assert live == "COMPLETED_UNVERIFIED" and cold != "VERIFIED", (live, cold)


def test_r82_a_row_locator_must_be_typed() -> None:
    assert rt._is_locator([1, "input|mode", "", "", "", []], 6)
    for bad in ([None, "k", "", "", "", []], [True, "k", "", "", "", []],
                [1, "k", "", None, "", []], [1, "k", "", "", 5, []]):  # fmt: skip
        assert not rt._is_locator(bad, 6), bad


# -- P1 #3: a null marker never drops one of two contradictions --------------


def _null_marker(digest: list[str]) -> Any:
    def fix(d: dict[str, Any]) -> dict[str, Any]:
        values = d.get("contradicted_values")
        if not isinstance(values, list) or not digest:
            return d
        return {**d, "contradicted_values": [
            None if isinstance(m, list) and m[2] == digest[0] else m for m in values
        ]}  # fmt: skip

    return lambda obj: _walk(obj, fix)


@pytest.mark.parametrize(
    "member", [None, 17, {"a": 1}, ["mode", "", "x"], ["mode", "", "x", None]]
)
def test_r82_a_malformed_marker_member_fails_closed(
    tmp_path: Path, member: Any
) -> None:
    name = f"r82-marker-{abs(hash(json.dumps(member)))}"
    live, task = _run(tmp_path / "wal.jsonl", name)
    _r69_view(live, task, "Ref: Beta\nID: A\nMode: Inactive",
              [("#m", "Mode", "Inactive"), ("#m2", "Mode", "Pending")])  # fmt: skip
    ep = live._v3.ep(live.get_state("r", name))
    pending = rt._echo_digest(ep, "mode", "", "Pending", ep.views)
    copy = tmp_path / "copy.jsonl"
    shutil.copy(tmp_path / "wal.jsonl", copy)
    text = copy.read_text()
    assert pending in text
    _rewrite(copy, _null_marker([pending]))
    if member is not None:
        copy.write_text(copy.read_text().replace("null", json.dumps(member)))
    assert pending not in copy.read_text()
    cold = _cold(copy)
    for tr in (live, cold):
        _r69_view(tr, task, FINAL)
    claims = [_claim(tr, tr.get_state("r", name)) for tr in (live, cold)]
    # Before R82: cold VERIFIED, the ``null`` dropped and ``Inactive`` an echo.
    assert claims == ["COMPLETED_UNVERIFIED"] * 2, claims


# -- P1 #4: sibling rows a history heading holds stay history ----------------

ARCHIVED_SIBLINGS = (
    'History:\n  {"Ref":"Beta","x":{"ID":"X"},"y":{"ID":"Y"}}\n    Zone: Copper7\n'
    '{"ID":"A","Ref":"Beta"}\n{"ID":"B","Zone":"Copper7"}'
)
REF_ZONE = [
    ("record", "record_identity", "Ref", "Beta"),
    ("write:zone", "write", "Zone", "Copper7"),
]


def test_r82_archived_siblings_never_prove_a_write() -> None:
    # Before R82: True, ``Ref`` and ``Zone`` read apart from ``History:``.
    assert not _strict(ARCHIVED_SIBLINGS, REF_ZONE)
    # Not history, the same row is a current record that proves both.
    assert _strict(ARCHIVED_SIBLINGS.replace("History:\n", ""), REF_ZONE)
    for parts in tf.json_record_parts(ARCHIVED_SIBLINGS)[:2]:
        assert all("Ref" not in p or "History:" in p for p in parts), parts


@pytest.mark.parametrize("via", ["screen", "read_back"])
def test_r82_archived_siblings_never_read_back(via: str) -> None:
    text = ARCHIVED_SIBLINGS.replace("    Zone:", "    Mode: Active\n    Zone:")
    assert not _views(f"r82-archived-siblings-{via}", [text], via)


# -- P1 #5: a fallback label proves a record only as one label ---------------

FALLBACK = (
    "Billing Currency: EUR | Payment Currency: USD\n"
    '{"ID":"A","Ref":"Beta","Billing Currency":"USD","Payment Currency":"EUR"}\n'
    '{"ID":"B","Settlement Currency":"EUR"}'
)


def test_r82_fallback_labels_never_prove_jointly() -> None:
    # Before R82: True, shared ``Billing`` and A's ``Payment`` each proving.
    assert not _strict(FALLBACK, CURRENCY)
    # One label proved on every part showing it still proves it.
    same = FALLBACK.replace('"USD","Payment Currency":"EUR"', '"EUR"')
    assert _strict(same.replace(" | Payment Currency: USD", ""), CURRENCY)
    assert _strict(
        'Billing Currency: EUR\n{"ID":"A","Ref":"Beta"}\n{"ID":"B"}', CURRENCY
    )


FALLBACK_CASES = [
    FALLBACK,
    FALLBACK.replace('"Billing Currency":"USD",', ""),
    FALLBACK.replace('"Payment Currency":"EUR"', '"Payment Currency":"USD"'),
    FALLBACK.replace("Payment Currency: USD", "Payment Currency: EUR"),
    'Billing Currency: EUR\n{"ID":"A","Ref":"Beta","Payment Currency":"EUR"}\n'
    '{"ID":"B"}',
]


@pytest.mark.parametrize("text", FALLBACK_CASES)
def test_r82_fallback_parts_read_as_the_whole_record(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    from openadapt import transducer_obligations as tob

    apart = _strict(text, CURRENCY)
    monkeypatch.setattr(tob, "json_record_parts",
                        lambda t: [(r,) for r in tf.json_records(t)])  # fmt: skip
    assert _strict(text, CURRENCY) == apart, text


# -- P2 #6: two keys jointly excluding every candidate read linearly ----------


def _meets(monkeypatch: pytest.MonkeyPatch, n: int) -> int:
    fs = frozenset
    saved = [[{"id": fs("A"), "ref": fs("X"), f"w{i}.id": fs("A")} for i in range(n)]]
    gone = [
        {"id": fs("A" if i % 2 else "B"), "ref": fs("Y" if i % 2 else "X"),
         f"g{i}.id": fs("x")}
        for i in range(n)
    ]  # fmt: skip
    calls = [0]
    real = rt._meet

    def counted(*a: Any) -> Any:
        calls[0] += 1
        return real(*a)

    monkeypatch.setattr(
        rt, "current_record_parts", lambda t, keep=(): [(str(i),) for i in range(n)]
    )
    monkeypatch.setattr(rt, "_record_ids_in", lambda parts, *a: gone[int(parts[0])])
    monkeypatch.setattr(rt, "_meet", counted)
    try:
        w = rt.SavedWrite("input|mode", "Active", 1, confirmed=True)
        w.record = saved
        rt._disprove(w, "x", [w], "s", lambda p: True)
    finally:
        monkeypatch.undo()
    assert w.record == saved  # none of them may be ``(A, X)``
    return calls[0]


def test_r82_jointly_excluded_candidates_read_linearly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = [_meets(monkeypatch, n) for n in (16, 32, 64, 128)]
    # Before R82: 128 / 512 / 2,048 / 8,192.
    assert all(c <= n for c, n in zip(counts, (16, 32, 64, 128))), counts


def test_r82_meets_any_is_meet_on_every_candidate() -> None:
    fs = frozenset
    rng = random.Random(82)
    keys = ["id", "ref", "key", "w.id"]

    def one() -> dict[str, frozenset[str]]:
        return {k: fs(rng.sample("ABC", rng.randint(1, 2))) for k in keys
                if rng.random() < 0.6}  # fmt: skip

    for _ in range(2000):
        view = [one() for _ in range(rng.randint(1, 6))]
        ids = one()
        want = any(rt._meet(ids, c) is not None for c in view)
        assert rt._Index(view).meets_any(ids) is want, (ids, view)


# -- P2 #7: an envelope's identity is shared when children name none ---------


def _unnamed_children(n: int) -> str:
    env: dict[str, Any] = {"Ref": "x" * (16 * n)}
    env.update({f"r{i}": {"Mode": "Active", "Zone": f"Z{i}"} for i in range(n)})
    return json.dumps(env)


def test_r82_an_envelope_naming_the_record_is_shared_once() -> None:
    counts = [_parts_chars(_unnamed_children(n)) for n in (32, 64, 128, 256)]
    # Before R82: ~4x a doubling (269,458 / 1,063,314 at 128 / 256).
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert len(tf.current_record_parts(_unnamed_children(4))) == 4


UNNAMED_CASES = [
    '{"Ref":"Beta","a":{"Mode":"Active","Zone":"Copper7"},"b":{"Mode":"Inactive"}}',
    '{"ID":"E","g":{"Ref":"Beta","a":{"Mode":"Active","Zone":"Copper7"},'
    '"b":{"Mode":"Inactive"}}}',
    '{"Ref":"Beta","Key":"K","a":{"Mode":"Active","Zone":"Copper7"},'
    '"b":{"Mode":"Active"}}',
    '  {"Ref":"Beta","a":{"Mode":"Active","Zone":"Copper7"},"b":{"Mode":"Active"}}',
    'Results:\n  {"Ref":"Beta","a":{"Mode":"Active","Zone":"Copper7"},'
    '"b":{"Mode":"Inactive"}}',
    '{"Ref":"Beta","a":{"Mode":"Active","x":{"Note":"y"}},"b":{"Mode":"Active",'
    '"Zone":"Copper7"}}',
]  # fmt: skip


@pytest.mark.parametrize("text", UNNAMED_CASES)
def test_r82_unnamed_children_read_as_the_whole_line(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    _reads_as_whole(monkeypatch, text)


# -- P2 #8: an indented line of siblings reads its indent once ----------------


def _indented(n: int) -> str:
    env = {f"r{i}": {"ID": f"R{i}", "Mode": "Active"} for i in range(n)}
    return "Ref: Beta\n  " + json.dumps(env)


def test_r82_an_indented_line_reads_its_indent_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []
    real = tf._lead

    def counted(row: str) -> str:
        calls.append(len(row))
        return real(row)

    monkeypatch.setattr(tf, "_lead", counted)
    for read in (tf.current_record_parts, tf.json_records):
        calls.clear()
        assert len(read(_indented(64))) == 64
        # Before R82: once a sibling, each copying the row (``row.lstrip()``).
        assert len(calls) <= 1, (read, len(calls))
    monkeypatch.undo()
    row = " \t " + "x" * 100_000
    assert tf._lead(row) == " \t " and tf._lead("abc") == "" and tf._lead("  ") == "  "


# -- P2 #9: a long heading over many records is one shared part --------------


def _long_heading(n: int) -> str:
    rows = [f'  {{"ID":"R{i}","Ref":"Beta"}}' for i in range(n)]
    return "\n".join(["H" * (16 * n) + ":", *rows])


def test_r82_a_long_heading_is_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    counts = [_pin_chars(monkeypatch, _long_heading(n)) for n in (32, 64, 128)]
    # Before R82: 17,429 / 67,637 / 266,385.
    assert all(r <= 2.3 for r in _ratios(counts)), counts
    assert counts[-1] <= 4 * len(_long_heading(128)), counts


HEADING_CASES = [
    'Results:\n  {"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}\n'
    '  {"ID":"B","Mode":"Inactive"}',
    'Zone:\n  {"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}\n'
    '  {"ID":"B","Mode":"Active"}',
    'Ref:\n  {"ID":"A","Ref":"Beta","Mode":"Active","Zone":"Copper7"}\n'
    '  {"ID":"B","Ref":"Beta"}',
    'Ref: Beta\nResults:\n  Seen by: x\n  {"ID":"A","Mode":"Active","Zone":"Copper7"}'
    '\n  {"ID":"B","Mode":"Active"}',
]  # fmt: skip


@pytest.mark.parametrize("text", HEADING_CASES)
def test_r82_a_shared_heading_reads_as_the_whole_record(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    _reads_as_whole(monkeypatch, text)


# -- P2 #10: a one-word value is found in time linear in the text -----------


def _cpu(fn: Any) -> float:
    start = time.process_time()
    fn()
    return time.process_time() - start


def test_r82_a_punctuation_run_is_read_linearly() -> None:
    from openadapt_types import evidence as shared

    for spans in (_evidence._spans, shared._spans):
        times = [
            min(_cpu(lambda n=n: spans("!" * (n - 2) + "?!", "!" * (2 * n)))
                for _ in range(3))
            for n in (16384, 32768, 65536)
        ]  # fmt: skip
        # Before R82: 0.013 / 0.041 / 0.145 CPU seconds.
        assert times[2] < 0.05 and times[2] < 8 * times[0] + 0.01, times
        hit = "!" * 65534 + "?!"
        times = [
            min(_cpu(lambda n=n: spans(hit[-(n - 2) - 2 :], "!" * (2 * n) + hit))
                for _ in range(3))
            for n in (16384, 32768, 65536)
        ]  # fmt: skip
        assert times[2] < 8 * times[0] + 0.02, times


SINGLE_CASES = [
    ("!!", "!!!!!"),
    ("?!", "!?!?! ?! a?!"),
    ("ab", "ab abab ab-ab ab.ab xab ab_ ab"),
    ("aa", "aaa aa aaaa aa"),
    ("İşlendi", "işlendi İŞLENDİ islendi"),
    ("straße", "STRASSE straße STRAßE"),
    ("σ", "Σ ς σ σς"),
    ("long", "ſong LONG long"),
    ("12", "12 1,12 12:30 12.5 a12"),
    ("a", "a-b a's (a) a"),
    ("µ", "μ µ Μ"),
]


def _want(value: str, text: str) -> list[tuple[int, int]]:
    pattern = re.compile(r"(?<!\w)" + re.escape(value), re.IGNORECASE)
    return [
        m.span()
        for m in (pattern.match(text, i) for i in range(len(text)))
        if m and _evidence._left_ok(text, m.start())
        and _evidence._right_ok(text, m.end())
    ]  # fmt: skip


@pytest.mark.parametrize(("value", "text"), SINGLE_CASES)
def test_r82_one_word_spans_match_re(value: str, text: str) -> None:
    from openadapt_types import evidence as shared

    want = _want(value, text)
    assert _evidence._spans(value, text) == want
    assert shared._spans(value, text) == want


def test_r82_one_word_spans_match_re_at_random() -> None:
    rng = random.Random(82)
    alphabet = "aAbB!?.- _:1İiıſsSσςΣ"
    for _ in range(3000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 24)))
        value = "".join(rng.choice(alphabet.replace(" ", "")) for _ in range(
            rng.randint(1, 4)))  # fmt: skip
        assert _evidence._spans(value, text) == _want(value, text), (value, text)


def test_r82_one_word_spans_compile_nothing() -> None:
    before = len(re._cache)  # type: ignore[attr-defined]
    for i in range(50):
        _evidence._spans(f"v{i}!", f"x v{i}! y" * 3)
    assert len(re._cache) == before  # type: ignore[attr-defined]
