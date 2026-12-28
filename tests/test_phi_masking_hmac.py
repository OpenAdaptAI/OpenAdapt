"""Keyed synthesis shifter and the raw-value egress check.

``FormatPreservingPhiShifter`` keys its surrogates and opaque tokens per
session, and ``TraceSynthesizer`` refuses a payload whose data fields hold a
raw demonstration value whole, whatever the vocabulary allows. The keyed
screenshot twins and the masking of values no dossier listed are tested with
Flow (``packages/flow/tests/test_synthetic_twin_mask_keyed.py``).

Every name here is made up.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from pathlib import Path
from typing import Any

import pytest

from openadapt.demo_synthesis import (
    FormatPreservingPhiShifter,
    RawValueEgressError,
    raw_value_leaks,
)

TEST_SECRET = b"phi-masking-hmac-test-secret-32b"


# -- shifter ---------------------------------------------------------------


def test_shifter_default_secret_is_random_per_session() -> None:
    today = dt.date(2026, 12, 1)
    a = FormatPreservingPhiShifter(today_ref=today)
    b = FormatPreservingPhiShifter(today_ref=today)
    ids = [f"{n:06d}" for n in range(731900, 731940)]
    same = sum(a.shift_identifier(i) == b.shift_identifier(i) for i in ids)
    assert same <= 2


def test_shifter_opaque_tokens_are_keyed() -> None:
    today = dt.date(2026, 12, 1)
    s = FormatPreservingPhiShifter(TEST_SECRET, today_ref=today)
    sample = "free text a person wrote"
    assert s.opaque(sample) == "<OPAQUE_1>"
    assert s.opaque(sample) == "<OPAQUE_1>"
    assert s.opaque("other text") == "<OPAQUE_2>"
    unkeyed = hashlib.sha256(sample.encode("utf-8")).hexdigest()
    assert unkeyed not in s._opaque
    assert all("free" not in k for k in s._opaque)


# -- raw-value egress check ----------------------------------------------


def test_raw_value_leaks_counts_whole_raw_values() -> None:
    wire = '{"narration":"search Tanaka then click go","id":"731942"}'
    assert raw_value_leaks(wire, {"Tanaka", "731942", "Haddad"}) == 2
    assert raw_value_leaks({"demonstrations": [{"n": 731942}]}, {"731942"}) == 1


def test_raw_value_leaks_skips_trusted_and_short_values() -> None:
    wire = '{"narration":"click go then save","n":"12"}'
    assert raw_value_leaks(wire, {"Save", "12"}, trusted_literals={"save"}) == 0


def test_raw_value_made_of_ordinary_words_is_not_exempt() -> None:
    """A recorded note such as "Open View" is made of words any vocabulary
    holds; it is still a raw value and still refused."""
    wire = '{"narration":"click Open View then go"}'
    assert raw_value_leaks(wire, {"Open View"}) == 1
    assert raw_value_leaks(wire, {"Open View"}, trusted_literals={"open view"}) == 0
    # A single ordinary word is not exempt either, and spacing doesn't hide one.
    assert raw_value_leaks(wire, {"View"}) == 1
    assert raw_value_leaks('{"narration":"click Open   View"}', {"Open View"}) == 1
    assert raw_value_leaks(wire, {"Open\tView"}) == 1


def test_raw_value_leaks_ignores_structural_fields_only() -> None:
    payload = {
        "instructions": "fill(anchor, value) then click",
        "input_schema": {"fill": "string"},
        "today_ref": "2026-12-01",
        "checker_feedback": ["firewall:fill"],
        "demonstrations": [
            {"events": [{"op": "fill", "anchor": "fill", "value": "Quenby"}]}
        ],
        "narration": "Search for the person.",
    }
    # "fill" shows only in structural fields; "Quenby" is demonstration data.
    assert raw_value_leaks(payload, {"fill"}) == 0
    assert raw_value_leaks(payload, {"Quenby"}) == 1
    # Object keys are structure too.
    assert raw_value_leaks({"Quenby": "x"}, {"Quenby"}) == 0


def test_raw_value_leaks_matches_whole_words_only() -> None:
    assert raw_value_leaks('{"t":"Tanakaville"}', {"Tanaka"}) == 0


def test_raw_value_leaks_decodes_json_escaped_values() -> None:
    wire = '{"t":"Ren\\u00e9e"}'
    assert raw_value_leaks(wire, {"Renée"}) == 1


def test_synthesizer_refuses_a_payload_with_a_raw_value(tmp_path: Path) -> None:
    pytest.importorskip("openadapt_kernel.egress_guard")
    from test_demo_synthesis import (
        OUT_SCHEMA,
        PROGRAM,
        SCHEMA,
        StubTransport,
        _catalog,
        _traces,
    )

    from openadapt.demo_synthesis import TraceSynthesizer

    transport = StubTransport(PROGRAM)
    synth = TraceSynthesizer(
        transport=transport,
        egress_ledger=tmp_path / "ledger.jsonl",
        shifter=FormatPreservingPhiShifter(TEST_SECRET, today_ref=dt.date(2026, 12, 1)),
        catalog=_catalog(),
        input_schema=SCHEMA,
        output_schema=OUT_SCHEMA,
        narration="Search for the person and click go.",
    )
    real_payload = synth._payload

    def leaky_payload(*args: Any, **kwargs: Any) -> Any:
        payload = real_payload(*args, **kwargs)
        payload["narration"] = "Tanaka"  # a raw demonstration name
        return payload

    synth._payload = leaky_payload  # type: ignore[method-assign]
    with pytest.raises(RawValueEgressError) as info:
        synth.synthesize(
            _traces(), replay=lambda code, trace: trace.output, held_out_index=2
        )
    assert "Tanaka" not in str(info.value)
    assert transport.sent == []


def test_synthesizer_refuses_a_raw_note_made_of_vocabulary_words(
    tmp_path: Path,
) -> None:
    """The narration's vetting keeps words the vocabulary holds one by one,
    so a recorded note made of them ("Open View") reached the transport
    whole. The raw-value check refuses it."""
    pytest.importorskip("openadapt_kernel.egress_guard")
    from test_demo_synthesis import (
        OUT_SCHEMA,
        PROGRAM,
        SCHEMA,
        StubTransport,
        _catalog,
        _traces,
    )

    from openadapt.demo_synthesis import TraceSynthesizer

    traces = _traces()
    traces[0].output["status"] = "Open View"  # a recorded free-text value
    transport = StubTransport(PROGRAM)
    synth = TraceSynthesizer(
        transport=transport,
        egress_ledger=tmp_path / "ledger.jsonl",
        shifter=FormatPreservingPhiShifter(TEST_SECRET, today_ref=dt.date(2026, 12, 1)),
        catalog=_catalog(),
        input_schema=SCHEMA,
        output_schema=OUT_SCHEMA,
        narration="Open View for the person and click go.",
    )
    with pytest.raises(RawValueEgressError):
        synth.synthesize(
            traces,
            replay=lambda code, trace: trace.output,
            held_out_index=2,
            allowed_literals=("OK", "open", "view"),
        )
    assert transport.sent == []
