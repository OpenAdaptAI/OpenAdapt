"""A URI's kept closer before a trailing period is still its own, a history
header later on a line never keeps an archived lead on the record the line
starts, and a JSON object after other text on its line is read whole, never
parted at the ``,`` between its keys (Grok R96).

``https://a.test/wiki/Item_(draft).`` asks for its ``)`` and its ``.``:
``Link: https://a.test/wiki/Item_(draft)`` is cut short, never the value,
and a text with no URI shows none of it. ``ID: A | Ref: Beta | History:``
then ``Beta | ID: B | ... | History: | Note: gone`` leaves ``Beta`` to
``A``'s ``History:`` however short the second header leaves the line.
``Beta | {"ID":"B","Mode":"Active","Zone":"Copper7"}`` under it shows no
``Mode`` nor ``Zone`` of ``A``, in either key order, as the object alone
shows none. A URI before ``n`` closers is still read in ``O(n)``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from test_transducer_fresh_view import _Agent, _claim, _input, _screen, _task
from test_transducer_record_r92 import _read_back, _rejects
from test_transducer_record_r95 import _linear

from openadapt import transducer_fields as tf
from openadapt import transducer_quantity as tq
from openadapt.simplex_transducer import SimplexTransducer, SupervisorConfig

# -- P1 #1: a URI's kept closer before trailing punctuation -----------------

ASKED = [
    "https://a.test/wiki/Item_(draft).",
    "https://a.test/wiki/Item_[draft].",
    "https://a.test/wiki/Item_{draft}.",
    "urn:example:Item_(draft).",
    "https://a.test/wiki/Item_(draft))",
    "https://a.test/wiki/Item_(draft):",
    "https://a.test/?op=.)",
]


@pytest.mark.parametrize("uri", ASKED)
def test_r96_a_kept_closer_before_its_end_is_the_uris_own(uri: str) -> None:
    # Before R96: ``_own_uri_end`` read ``""``, so any text showed it.
    assert tf._own_uri_end(uri) == uri
    assert not tf.shows_whole_uri(uri, "no uri here")
    assert not tf.shows_whole_uri(uri, f"Link: {uri[:-1]}")
    assert tf.shows_whole_uri(uri, f"Link: {uri}")


def test_r96_a_url_ending_a_sentence_still_compares_without_it() -> None:
    assert tq.url_key("https://a.test/wiki/Item_(draft).") == (
        "https://a.test/wiki/Item_(draft)"
    )
    assert tq.url_key("https://a.test/A|ready") == ""


def _link(name: str, value: str, shown: str) -> str:
    """Link saved as ``value`` with no pinned record, then ``shown`` read
    back: the claim."""
    plan = {"fields": [{"selector": "#l", "name": "Link", "value": value}],
            "submit_selector": "#save", "submit_dom_id": ""}  # fmt: skip
    commit = {"type": "fill_form", "is_commit": True, "raw_action": {"form_plan": plan}}
    tr = SimplexTransducer(
        _Agent([commit] + [{"type": "click"}] * 3),
        config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    save = {"selector": "#save", "tag": "button", "text": "Save", "id": "save"}
    tr.act(_screen(_input("#l", "Link", ""), save), _task(name))
    state = tr.get_state("r", name)
    tr._v3.mark_read_back(state, shown)
    return _claim(tr, state)


def test_r96_a_url_read_back_cut_short_of_its_end_is_unverified() -> None:
    value = "https://a.test/wiki/Item_(draft)."
    # Before R96: VERIFIED.
    assert _link("r96-link-cut", value, "Link: https://a.test/wiki/Item_(draft)") == (
        "COMPLETED_UNVERIFIED"
    )
    assert _link("r96-link-own", value, f"Link: {value}") == "VERIFIED"


@pytest.mark.parametrize(
    "make",
    [
        lambda n: "https://a.test/x" + ")" * n,
        lambda n: "https://a.test/x" + ")" * n + "x",
        lambda n: "https://a.test/wiki/Item_(draft)" + "." * n,
    ],
    ids=["closers", "closers-then-text", "periods"],
)
def test_r96_a_uri_before_many_closers_is_read_linearly(
    make: Callable[[int], str],
) -> None:
    for read in (tf.iter_uri_spans, tf._own_uri_end):
        times = _linear(read, make, (8192, 16384, 32768))
        assert times[-1] < 200.0, times


# -- P1 #2: a later history header never keeps an archived lead -------------

SHORTENED = [
    "ID: A | Ref: Beta | History:\n"
    "Beta | ID: B | Mode: Active | Zone: Copper7 | History: | Note: gone",
    "ID: A | Ref: Beta | History:\n"
    "Beta | ID: B | Mode: Active | History: | Note: archived\nZone: Copper7",
]


@pytest.mark.parametrize("text", SHORTENED, ids=["header-ending", "zone-below"])
def test_r96_a_lead_history_takes_is_never_the_record_below_however_short(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str
) -> None:
    # Before R96: screen, read back and cold VERIFIED, the second header
    # leaving the line shorter than its row, so ``Beta`` stayed ``B``'s.
    _rejects(monkeypatch, tmp_path, text)
    rows, _found, _places, _blocks = tf._records(text)
    assert rows[1].startswith(tf.FIELD_BARRIER * 4 + " | ID: B | Mode: Active")


# -- P2 #3: a JSON object after other text on its line is read whole --------

BODIES = [
    '{"ID":"B","Mode":"Active","Zone":"Copper7"}',
    '{"ID":"B","Zone":"Copper7","Mode":"Active"}',
]


@pytest.mark.parametrize("body", BODIES, ids=["mode-first", "zone-first"])
@pytest.mark.parametrize("lead", ["Beta", "Gamma"])
def test_r96_a_json_object_after_a_lead_shows_no_key_of_the_record(
    lead: str, body: str
) -> None:
    # Before R96: [True, False] or [False, True], ``,"Mode":"Active"`` read
    # as a field of ``A``.
    text = f"ID: A | Ref: Beta | History:\n{lead} | {body}"
    assert _read_back(body) == [False, False]
    assert _read_back(text) == [False, False]
    line = f"{lead} | {body}"
    assert tf.split_fields(line) == [line]


def test_r96_a_json_object_in_a_value_leaves_the_records_own_fields() -> None:
    text = 'ID: A | Ref: Beta | Mode: Active | Zone: Copper7 | Note: {"x":"a, Mode: b"}'
    assert _read_back(text) == [True, True]
    assert tf.split_fields(text)[-1] == 'Note: {"x":"a, Mode: b"}'


@pytest.mark.parametrize(
    "line",
    [
        'Note: {"a": 1 | Mode: Active',  # never closed: no object
        "Note: {not json}, Mode: Active",  # closed, not JSON
        'Note: {"a": "}", Mode: Active',  # a brace a string holds
    ],
)
def test_r96_braces_that_hold_no_object_still_part_a_line(line: str) -> None:
    assert tf.split_fields(line)[-1] == "Mode: Active"
