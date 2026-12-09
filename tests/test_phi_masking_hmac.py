"""Keyed twins, unlisted-value masking and the raw-value egress check.

``SyntheticTwinProjector`` twins used to come from an unkeyed SHA-256 with a
default seed of 0, so anyone could hash every six-digit MRN and read the
original back from its twin. They now come from HMAC-SHA256 under a random
per-session key. These tests pin that, the masking of values no dossier
listed, and the check that no raw demonstration value leaves in a synthesis
payload.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import warnings
from pathlib import Path
from typing import Any

import pytest

# The launcher CI installs the published openadapt-flow, which predates the
# keyed twins; the monorepo flow suite runs these against the source tree.
_mask = pytest.importorskip("openadapt_flow.runtime.synthetic_twin_mask")
if not hasattr(_mask, "InsecureTwinSeedWarning"):
    pytest.skip(
        "installed openadapt-flow predates keyed twins", allow_module_level=True
    )
InsecureTwinSeedWarning = _mask.InsecureTwinSeedWarning
SyntheticTwinProjector = _mask.SyntheticTwinProjector
_gen_member_id = _mask._gen_member_id

from openadapt.demo_synthesis import (  # noqa: E402
    FormatPreservingPhiShifter,
    RawValueEgressError,
    raw_value_leaks,
)

TEST_SECRET = b"phi-masking-hmac-test-secret-32b"


def _twin_of(projector: SyntheticTwinProjector, raw: str) -> str:
    masked, count = projector.mask_text(raw)
    assert count >= 1
    return masked


# -- keyed twins ----------------------------------------------------------


def test_default_projectors_use_independent_random_keys() -> None:
    raws = [f"MRN-{n:06d}" for n in range(731900, 731940)]
    a = SyntheticTwinProjector()
    b = SyntheticTwinProjector()
    twins_a = [a.project(r, category="member_id") for r in raws]
    twins_b = [b.project(r, category="member_id") for r in raws]
    # With 40 IDs, two random keys agreeing on most twins means no key at all.
    same = sum(x == y for x, y in zip(twins_a, twins_b))
    assert same <= 2
    assert a._hkey != b._hkey and len(a._hkey) == 32


def test_twin_cannot_be_reversed_by_hashing_candidates_without_the_key() -> None:
    """An attacker who knows the code but not the key builds a forward table
    of every four-digit ID under a guessed key (the old default, seed 0, or
    any other) and looks the observed twin up. It must not find the raw ID."""
    victim = SyntheticTwinProjector()
    raw = "MRN-4812"
    twin = victim.project(raw, category="member_id")

    old_seed_zero = hashlib.sha256(b"openadapt-twin-test-seed:0").digest()
    for guess in (b"\x00" * 32, old_seed_zero, TEST_SECRET):
        table: dict[str, set[str]] = {}
        for n in range(10_000):
            cand = f"MRN-{n:04d}"
            table.setdefault(_gen_member_id(guess, cand, 0), set()).add(cand)
        # Either no candidate maps to the twin, or the raw ID hides among the
        # chance collisions; never a unique hit on the raw value.
        assert table.get(twin, set()) != {raw}

    # The holder of the key reverses it locally, as unmask needs.
    assert victim.unproject(twin) == raw


def test_explicit_secret_gives_matching_twins() -> None:
    a = SyntheticTwinProjector({"mrn": "MRN-448812"}, secret=TEST_SECRET)
    b = SyntheticTwinProjector({"mrn": "MRN-448812"}, secret=TEST_SECRET)
    assert a.forward_map == b.forward_map


def test_short_secret_and_both_key_sources_are_refused() -> None:
    with pytest.raises(ValueError, match="16 bytes"):
        SyntheticTwinProjector(secret=b"short")
    with pytest.raises(ValueError, match="not both"):
        SyntheticTwinProjector(secret=TEST_SECRET, seed=1)


def test_seed_is_test_only_and_warns() -> None:
    with pytest.warns(InsecureTwinSeedWarning, match="only in tests"):
        a = SyntheticTwinProjector({"mrn": "MRN-448812"}, seed=3)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", InsecureTwinSeedWarning)
        b = SyntheticTwinProjector({"mrn": "MRN-448812"}, seed=3)
    assert a.forward_map == b.forward_map


def test_default_projector_does_not_warn() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error", InsecureTwinSeedWarning)
        SyntheticTwinProjector({"name": "Ada Lovelace"})


def test_twin_is_still_bijective_and_format_preserving() -> None:
    p = SyntheticTwinProjector({"patient_name": "Ada Lovelace", "ssn": "123-45-6789"})
    masked, _ = p.mask_text("Ada Lovelace SSN 123-45-6789")
    assert "Lovelace" not in masked and "123-45-6789" not in masked
    assert re.search(r"\b\d{3}-\d{2}-\d{4}\b", masked)
    assert p.unmask_text(masked) == "Ada Lovelace SSN 123-45-6789"


# -- values no dossier listed --------------------------------------------


@pytest.mark.parametrize(
    "text, raw",
    [
        ("Patient: Margaret Okonkwo", "Margaret Okonkwo"),
        ("Patient Name: Okonkwo, Margaret", "Okonkwo, Margaret"),
        ("Subscriber: Dmitri Valcourt", "Dmitri Valcourt"),
        ("Referred by Dr. Halvorsen", "Halvorsen"),
        ("OKONKWO, Margaret  Room 4", "OKONKWO, Margaret"),
        ("MRN: 00731942", "00731942"),
        ("Chart # A73194", "A73194"),
        ("Account No. 55-1029", "55-1029"),
        ("DOB: 4/14/88", "4/14/88"),
        ("Ref 8812345 pending", "8812345"),
        ("SSN 123-45-6789", "123-45-6789"),
        ("Call (617) 555-0142", "(617) 555-0142"),
        ("mail ada.l@clinic.example.org", "ada.l@clinic.example.org"),
    ],
)
def test_unlisted_values_are_masked(text: str, raw: str) -> None:
    p = SyntheticTwinProjector()  # empty dossier: nothing pre-listed
    masked, count = p.mask_text(text)
    assert count >= 1
    assert raw not in masked
    assert p.unmask_text(masked) == text


@pytest.mark.parametrize(
    "text",
    [
        "Save Changes",
        "Cancel",
        "Submit Claim",
        "Patient Portal",
        "Page 2 of 14",
        "Total: $120.00 due",
        "Username: admin",
        "OK, Cancel",
        "CSV, Excel",
        "FAQ, Help",
    ],
)
def test_screen_labels_without_values_are_left_alone(text: str) -> None:
    p = SyntheticTwinProjector()
    masked, _ = p.mask_text(text)
    for word in re.findall(r"[A-Za-z]{3,}", text):
        assert word in masked


def test_unlisted_name_label_stays_readable() -> None:
    masked, _ = SyntheticTwinProjector().mask_text("Patient: Margaret Okonkwo")
    assert masked.startswith("Patient: ")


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
    assert s.opaque("free text a person wrote") == "<OPAQUE_1>"
    assert s.opaque("free text a person wrote") == "<OPAQUE_1>"
    assert s.opaque("other text") == "<OPAQUE_2>"
    assert all("free" not in k for k in s._opaque)


# -- raw-value egress check ----------------------------------------------


def test_raw_value_leaks_counts_whole_raw_values() -> None:
    wire = '{"narration":"search Tanaka then click go","id":"731942"}'
    assert raw_value_leaks(wire, {"Tanaka", "731942", "Haddad"}) == 2


def test_raw_value_leaks_skips_vocabulary_and_short_values() -> None:
    wire = '{"narration":"click go then save","n":"12"}'
    assert raw_value_leaks(wire, {"Save", "12"}, allowed_words={"save"}) == 0


def test_raw_value_leaks_matches_whole_words_only() -> None:
    assert raw_value_leaks('{"t":"Tanakaville"}', {"Tanaka"}) == 0


def test_raw_value_leaks_finds_json_escaped_values() -> None:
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
