"""Keyed twins and the masking of values no dossier listed.

``SyntheticTwinProjector`` twins used to come from an unkeyed SHA-256 with a
default seed of 0, so anyone could hash every six-digit MRN and read the
original back from its twin. They now come from HMAC-SHA256 under a random
per-session key. These tests pin that, the masking of values no dossier
listed (in one OCR box, across a label box and its value box, and in
accented names), and the screenshot leak audit for those values.

Every name here is made up.
"""

from __future__ import annotations

import hashlib
import io
import re
import warnings

import pytest
from PIL import Image

from openadapt_flow.runtime.synthetic_twin_mask import (
    InsecureTwinSeedWarning,
    OcrTextBox,
    SyntheticTwinProjector,
    _gen_member_id,
    mask_screenshot_png,
)

TEST_SECRET = b"phi-masking-hmac-test-secret-32b"


def _png(width: int = 400, height: int = 120) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _legacy_unkeyed_mrn(raw: str, seed: int = 0) -> str:
    """Reproduce the old reversible unkeyed SHA-256 member-ID generator."""
    out = ["MRN-"]
    for i in range(4, len(raw)):
        digest = hashlib.sha256(f"{seed}:{i}:{raw}:{i}".encode("utf-8")).digest()
        out.append(str(int.from_bytes(digest[:8], "big") % 10))
    return "".join(out)


# -- keyed twins ----------------------------------------------------------


def test_default_projectors_use_independent_random_keys() -> None:
    raws = [f"MRN-{n:06d}" for n in range(731900, 731940)]
    a = SyntheticTwinProjector()
    b = SyntheticTwinProjector()
    twins_a = [a.project(r, category="member_id") for r in raws]
    twins_b = [b.project(r, category="member_id") for r in raws]
    # With 40 6-digit MRNs, two random keys agreeing on most twins means no key at all.
    same = sum(x == y for x, y in zip(twins_a, twins_b))
    assert same <= 2
    assert a._hkey != b._hkey and len(a._hkey) == 32


def test_six_digit_mrn_cannot_be_reversed_via_unkeyed_sha256_or_seed_zero() -> None:
    """A default-constructed projector never produces the legacy unkeyed
    SHA-256(0:...) output, and brute-forcing candidate MRNs under unkeyed
    hashes or guessed keys cannot uniquely recover the original."""
    victim = SyntheticTwinProjector()
    raw = "MRN-448812"
    twin = victim.project(raw, category="member_id")
    assert twin != raw
    assert twin != _legacy_unkeyed_mrn(raw, seed=0)
    assert twin != hashlib.sha256(f"0:{raw}".encode("utf-8")).hexdigest()
    assert twin != hashlib.sha256(raw.encode("utf-8")).hexdigest()

    # Check brute-force across 10,000 4-digit MRNs under guessed keys too.
    short_raw = "MRN-4812"
    short_twin = victim.project(short_raw, category="member_id")
    old_seed_zero = hashlib.sha256(b"openadapt-twin-test-seed:0").digest()
    for guess in (b"\x00" * 32, old_seed_zero, TEST_SECRET):
        table: dict[str, set[str]] = {}
        for n in range(10_000):
            cand = f"MRN-{n:04d}"
            table.setdefault(_gen_member_id(guess, cand, 0), set()).add(cand)
        assert table.get(short_twin, set()) != {short_raw}

    # The holder of the in-memory key still reverses locally.
    assert victim.unproject(twin) == raw
    assert victim.unproject(short_twin) == short_raw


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
        SyntheticTwinProjector({"name": "Corvina Ashdale"})


def test_twin_is_still_bijective_and_format_preserving() -> None:
    p = SyntheticTwinProjector(
        {"patient_name": "Corvina Ashdale", "ssn": "123-45-6789"}
    )
    masked, _ = p.mask_text("Corvina Ashdale SSN 123-45-6789")
    assert "Ashdale" not in masked and "123-45-6789" not in masked
    assert re.search(r"\b\d{3}-\d{2}-\d{4}\b", masked)
    assert p.unmask_text(masked) == "Corvina Ashdale SSN 123-45-6789"


# -- values no dossier listed --------------------------------------------


@pytest.mark.parametrize(
    "text, raw",
    [
        ("Patient: Marisol Quenby", "Marisol Quenby"),
        ("Patient Name: Quenby, Marisol", "Quenby, Marisol"),
        ("Subscriber: Dmitri Valcourt", "Dmitri Valcourt"),
        ("Referred by Dr. Halvorsen", "Halvorsen"),
        ("QUENBY, Marisol  Room 4", "QUENBY, Marisol"),
        ("MRN: 00731942", "00731942"),
        ("Chart # A73194", "A73194"),
        ("Account No. 55-1029", "55-1029"),
        ("DOB: 4/14/88", "4/14/88"),
        ("Ref 8812345 pending", "8812345"),
        ("SSN 123-45-6789", "123-45-6789"),
        ("Call (617) 555-0142", "(617) 555-0142"),
        ("mail c.ashdale@clinic.example.org", "c.ashdale@clinic.example.org"),
        # Accented and non-Latin names, and digit runs of any length.
        ("Patient: Renée Çelik", "Renée Çelik"),
        ("Patient: Øyvind Ærsland", "Øyvind Ærsland"),
        ("Member: Łucja Żmigrodzka", "Łucja Żmigrodzka"),
        ("Referred by Dr. Müller", "Müller"),
        ("ÇELIK, Renée  Room 4", "ÇELIK, Renée"),
        ("Patient: Ирина Волкова", "Ирина Волкова"),
        ("ID 4012888888881", "4012888888881"),
        ("Ref 12345678901234567890", "12345678901234567890"),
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
        "Patient: pending review",
    ],
)
def test_screen_labels_without_values_are_left_alone(text: str) -> None:
    p = SyntheticTwinProjector()
    masked, _ = p.mask_text(text)
    for word in re.findall(r"[A-Za-z]{3,}", text):
        assert word in masked


def test_unlisted_name_label_stays_readable() -> None:
    masked, _ = SyntheticTwinProjector().mask_text("Patient: Marisol Quenby")
    assert masked.startswith("Patient: ")


def test_label_in_the_box_before_marks_the_value() -> None:
    p = SyntheticTwinProjector()
    assert p.mask_text("Marisol Quenby") == ("Marisol Quenby", 0)
    masked, count = p.mask_text("Marisol Quenby", context="Patient:")
    assert count == 1 and "Quenby" not in masked
    assert p.unlisted_values("A73194", context="MRN:") == [("generic", "A73194")]
    # The context itself is never masked or returned.
    assert p.unlisted_values("Room 4", context="Patient: Marisol Quenby") == []


# -- screenshots ---------------------------------------------------------


@pytest.mark.parametrize(
    "boxes",
    [
        # Label and value in two boxes on one line.
        [("Patient:", (10, 10, 60, 20)), ("Marisol Quenby", (80, 10, 160, 20))],
        [("MRN:", (10, 10, 40, 20)), ("A73194", (60, 10, 80, 20))],
        # A label stacked above its value.
        [("Patient name:", (10, 10, 120, 20)), ("Renée Çelik", (10, 36, 140, 20))],
    ],
)
def test_screenshot_masks_a_value_whose_label_is_another_box(
    boxes: list[tuple[str, tuple[int, int, int, int]]],
) -> None:
    projector = SyntheticTwinProjector()
    ocr = [OcrTextBox(text, region) for text, region in boxes]
    _png_out, report = mask_screenshot_png(_png(), ocr, projector)
    assert report.masked_box_count == 1
    assert report.raw_dossier_leaks == 0 and report.unlisted_leaks == 0

    # Left unrepainted (a zero-width box), the value is reported as a leak,
    # so a caller that refuses on raw_dossier_leaks refuses on it.
    bare = [
        OcrTextBox(text, (x, y, w if i == 0 else 0, h))
        for i, (text, (x, y, w, h)) in enumerate(boxes)
    ]
    _png_out, leaked = mask_screenshot_png(_png(), bare, SyntheticTwinProjector())
    assert leaked.unlisted_leaks == 1
    assert leaked.raw_dossier_leaks == 1
    assert leaked.leaked_box_indices == (1,)
    assert any(k.startswith("unlisted:") for k in leaked.leaked_keys)


def test_screenshot_audit_flags_an_unlisted_value_painted_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    projector = SyntheticTwinProjector()
    monkeypatch.setattr(projector, "mask_text", lambda text, **_kw: (text, 1))
    boxes = [OcrTextBox("ID 4012888888881", (10, 10, 200, 20))]
    _png_out, report = mask_screenshot_png(_png(), boxes, projector)
    assert report.masked_box_count == 1
    assert report.unlisted_leaks == 1 and report.raw_dossier_leaks == 1


def test_screenshot_masks_a_name_split_over_three_boxes() -> None:
    boxes = [
        ("Patient:", (10, 10, 60, 20)),
        ("Marisol", (80, 10, 70, 20)),
        ("Quenby", (160, 10, 70, 20)),
    ]
    ocr = [OcrTextBox(text, region) for text, region in boxes]
    _png_out, report = mask_screenshot_png(_png(), ocr, SyntheticTwinProjector())
    assert report.masked_box_count == 2
    assert report.raw_dossier_leaks == 0

    bare = [OcrTextBox(text, (x, y, 0, h)) for text, (x, y, _w, h) in boxes]
    _png_out, leaked = mask_screenshot_png(_png(), bare, SyntheticTwinProjector())
    assert leaked.unlisted_leaks == 2
    assert leaked.leaked_box_indices == (1, 2)


def test_a_dossier_first_name_does_not_shield_the_unlisted_surname() -> None:
    projector = SyntheticTwinProjector({"first_name": "Marisol"})
    masked, _ = projector.mask_text("Patient: Marisol Quenby")
    assert "Marisol" not in masked and "Quenby" not in masked
    assert projector.unmask_text(masked) == "Patient: Marisol Quenby"


def test_screenshot_audit_counts_a_partly_masked_unlisted_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    projector = SyntheticTwinProjector({"first_name": "Marisol"})
    real = projector.mask_text

    def first_name_only(text: str, **_kw: object) -> tuple[str, int]:
        masked, _count = real(text)
        return masked.replace(projector.project("Quenby", category="name"), "Quenby"), 1

    monkeypatch.setattr(projector, "mask_text", first_name_only)
    boxes = [OcrTextBox("Patient: Marisol Quenby", (10, 10, 240, 20))]
    _png_out, report = mask_screenshot_png(_png(), boxes, projector)
    assert report.unlisted_leaks == 1 and report.raw_dossier_leaks >= 1
