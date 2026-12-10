"""A JSON object after unmatched braces, brackets or quotes on its line is
still read whole, never parted at the ``,`` between its keys (Grok R97).

``Ref: Beta | see {draft {"X":"1","Mode":"Active",...}``, ``Note: "see {" |
{...}``, ``Note: 5" pipe | {...}`` and ``Beta | { {"ID":"B",...}`` under a
history header show no ``Mode`` nor ``Zone`` of the record, as the object
alone shows none. Every object found is one :func:`json.loads` reads, every
one it reads after stray text is found, and a line is read in ``O(n)``
however its braces and quotes nest or fail.
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable

import pytest
from test_transducer_record_r92 import _read_back
from test_transducer_record_r95 import _linear

from openadapt import transducer_fields as tf

BODY = '{"X":"1","Mode":"Active","Zone":"Copper7","Y":"2"}'

ASKED = [
    f"Ref: Beta | see {{draft {BODY}",
    f'Ref: Beta | Note: "see {{" | {BODY}',
    'ID: A | Ref: Beta | History:\nBeta | { {"ID":"B","X":"1","Mode":"Active",'
    '"Zone":"Copper7","Y":"2"}',
    f'Ref: Beta | Note: 5" pipe | {BODY}',
    f"Ref: Beta | see {{ {{ {{draft {BODY}",
    f'Ref: Beta | see {{ "unclosed | {BODY}',
    f'Ref: Beta | see {{ "a {BODY}',
    f'Ref: Beta | see [ "a" }} ] {{ {BODY}',
    f'Ref: Beta | {{"a": {BODY}',
]


@pytest.mark.parametrize("text", ASKED)
def test_r97_an_object_after_stray_braces_or_quotes_shows_no_field(
    text: str,
) -> None:
    # Before R97: [True, True] after a stray brace, ``,"Mode":"Active"``
    # read as a field (a stray quote alone was already ignored).
    assert _read_back(BODY) == [False, False]
    assert _read_back(text) == [False, False]
    line = text.splitlines()[-1]
    start = line.rindex('{"')
    assert (start, len(line)) in tf._json_object_spans(line)


@pytest.mark.parametrize(
    "body",
    [
        '{"a":{"b":1},"Mode":"Active"}',
        '{"msg":"a { b }","Mode":"Active"}',
        '{"q":"say \\"hi\\" {","Mode":"Active"}',
        '{"a":[1,{"c":null},[true,false]],"n":-2.5e3,"u":"\\u0041"}',
        "{}",
        '{ "a" : [ ] , "b" : { } }',
    ],
)
def test_r97_a_valid_object_is_one_span(body: str) -> None:
    line = f"Note: x | {body}"
    assert tf._json_object_spans(line) == [(10, len(line))]
    assert tf.split_fields(line)[-1].endswith(body)


@pytest.mark.parametrize(
    "line",
    [
        'Note: {"a": 1 | Mode: Active',
        'Note: {"a": "}", Mode: Active',
        'Note: {"a": 01} {"b" 1} {"c":1,} {,} {"d":tru}',
        '{"a":"\\x"}',
    ],
)
def test_r97_text_holding_no_object_holds_no_span(line: str) -> None:
    assert tf._json_object_spans(line) == []


_PIECES = [*'{}[]":,\\ x\t', '"a"', "1", "-2.5e3", "true", "null", "NaN",
           "-Infinity", "\\u0041", '\\"', '{"k":', '"v"}']  # fmt: skip
_OBJECTS = [
    BODY,
    '{"a":{"b":1},"Mode":"Active"}',
    '{"msg":"a { b }","Mode":"Active"}',
    '{"a":[1,{"c":null}],"u":"\\u0041"}',
    "{}",
]


def _every_object(line: str) -> list[tuple[int, int]]:
    """Each object :func:`json.loads` reads at a ``{`` of ``line``, the one
    that starts first kept where two overlap."""
    read = json.JSONDecoder(strict=False).raw_decode
    out: list[tuple[int, int]] = []
    for at, ch in enumerate(line):
        if ch != "{" or (out and at < out[-1][1]):
            continue
        try:
            found, end = read(line, at)
        except ValueError:
            continue
        if isinstance(found, dict):
            out.append((at, end))
    return out


def test_r97_spans_are_exactly_the_objects_json_reads() -> None:
    rng = random.Random(97)
    for _ in range(50_000):
        pool = [_PIECES, _OBJECTS]
        line = "".join(
            rng.choice(pool[rng.random() < 0.2]) for _ in range(rng.randint(1, 14))
        )
        if rng.random() < 0.3:
            chars = list(line)
            for _ in range(rng.randint(1, 3)):
                chars[rng.randrange(len(chars))] = rng.choice('{}[]":, \\')
            line = "".join(chars)
        spans = tf._json_object_spans(line)
        assert spans == _every_object(line), line
        for a, b in spans:
            assert isinstance(json.loads(line[a:b], strict=False), dict)


@pytest.mark.parametrize(
    "make",
    [
        lambda n: "{" * n + "}" * n,
        lambda n: '{"a":' * n,
        lambda n: "{" + '"' * n,
        lambda n: '{"' * n,
        lambda n: '{"a":{"b":' * n,
        lambda n: '{"' + '\\"' * n,
        lambda n: '{"a":' * n + "1" + "}" * n,
        lambda n: f"{BODY} " * (n // 8),
    ],
    ids=[
        "braces",
        "keys",
        "quotes",
        "brace-quotes",
        "nested-keys",
        "escapes",
        "deep",
        "objects",
    ],
)
def test_r97_a_line_is_read_linearly(make: Callable[[int], str]) -> None:
    times = _linear(tf._json_object_spans, make, (4096, 8192, 16384))
    assert times[-1] < 200.0, times


def test_r97_an_object_nested_deeper_than_json_reads_is_none() -> None:
    # Found iteratively, but read as no object rather than raising.
    deep = '{"a":' * 100_000 + "1" + "}" * 100_000
    assert tf._json_object_spans(deep) == [(0, len(deep))]
    assert tf._json_pairs(deep) is None
