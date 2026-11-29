"""Unit and multi-run lifecycle tests for living program compilation.

Covers:
1. Automatic 2-run coincidence pruning (``prune_coincidences_from_two_runs``).
2. Incremental zero-PHI PrepareCard branch splicing (``splice_prepare_branch``,
   ``match_branch``, ``GuardedBranch``, ``LivingBranchTable``).
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import Any, Sequence

import pytest
from PIL import Image, ImageDraw, ImageFont

from openadapt_flow.cloud_prepare_bridge import compute_resolution_sha256
from openadapt_flow.compiler.living_program import (
    SLOT_TOKEN,
    GuardedBranch,
    LivingBranchTable,
    match_branch,
    prune_coincidences_from_two_runs,
    splice_prepare_branch,
)
from openadapt_flow.ir import Region
from openadapt_flow.pixel_prepare_card import OcrWord, extract_pixel_prepare_card
from openadapt_flow.runtime.constellation_grounder import (
    ConstellationGrounder,
    capture_constellation,
)


@dataclass(frozen=True)
class _FakeOcrLine:
    text: str
    region: Region
    confidence: float = 0.99


def _words_to_fake_lines(words: Sequence[OcrWord]) -> list[_FakeOcrLine]:
    return [
        _FakeOcrLine(
            text=w.text,
            region=(w.x, w.y, max(1, w.width), max(1, w.height)),
            confidence=w.confidence,
        )
        for w in words
    ]


def _transform_words(
    words: Sequence[OcrWord],
    *,
    scale: float = 1.0,
    dx: int = 0,
    dy: int = 0,
) -> list[OcrWord]:
    return [
        OcrWord(
            text=w.text,
            x=int(round(w.x * scale)) + dx,
            y=int(round(w.y * scale)) + dy,
            width=max(1, int(round(w.width * scale))),
            height=max(1, int(round(w.height * scale))),
            confidence=w.confidence,
        )
        for w in words
    ]


def _transform_region(
    region: Region,
    *,
    scale: float = 1.0,
    dx: int = 0,
    dy: int = 0,
) -> Region:
    x, y, w, h = region
    return (
        int(round(x * scale)) + dx,
        int(round(y * scale)) + dy,
        max(1, int(round(w * scale))),
        max(1, int(round(h * scale))),
    )


def _point_in_box(point: tuple[int, int], box: Region, pad: int = 6) -> bool:
    px, py = point
    x, y, w, h = box
    return (x - pad) <= px <= (x + w + pad) and (y - pad) <= py <= (y + h + pad)


# ---------------------------------------------------------------------------
# 1. Automatic 2-Run Coincidence Pruning
# ---------------------------------------------------------------------------


def _build_clinical_notes_screen(
    patient_rows: Sequence[str],
    *,
    include_decoy_save_button: bool = False,
) -> tuple[list[OcrWord], Region]:
    """Build OCR words for a clinical notes screen with static UI + dynamic rows."""
    save_note_region: Region = (160, 210, 92, 24)
    words: list[OcrWord] = [
        # Static UI header and action bar around Save Note
        OcrWord(text="Clinical Notes", x=40, y=30, width=130, height=16),
        OcrWord(text="Action", x=96, y=214, width=48, height=16),
        OcrWord(text="Save Note", x=160, y=214, width=92, height=16),
        OcrWord(text="Cancel", x=272, y=214, width=54, height=16),
    ]
    for idx, row_text in enumerate(patient_rows):
        words.append(
            OcrWord(
                text=row_text,
                x=40,
                y=68 + idx * 32,
                width=260,
                height=16,
            )
        )
    if include_decoy_save_button:
        # Distant unrelated panel with another Save Note button to verify zero wrong clicks.
        words.extend(
            [
                OcrWord(text="Billing Queue", x=560, y=30, width=120, height=16),
                OcrWord(text="Invoice", x=496, y=214, width=52, height=16),
                OcrWord(text="Save Note", x=560, y=214, width=92, height=16),
            ]
        )
    return words, save_note_region


def test_two_run_coincidence_pruning_restores_100pct_hit_rate_on_run3() -> None:
    """2-run pruning achieves 100% hit and 0 wrong clicks on Run 3."""
    run1_patients = [
        "James Alvarez MRN10041",
        "Maria Alvarez MRN10042",
        "Robert Chen MRN10043",
        "Elena Gomez MRN10044",
    ]
    run2_patients = [
        "Neil Patel MRN20081",
        "Priya Nair MRN20082",
        "Samuel Ortiz MRN20083",
        "Hannah Kim MRN20084",
    ]
    run3_scenarios = [
        # Empty search results (zero patient rows)
        [],
        # Completely different patients
        [
            "Aisha Khan MRN30110",
            "Devon Brooks MRN30111",
            "Lucas Meyer MRN30112",
            "Chloe Park MRN30113",
        ],
        # Single unrelated patient row
        ["Omar Farooq MRN40999"],
    ]

    run1_words, save_region = _build_clinical_notes_screen(
        run1_patients, include_decoy_save_button=True
    )
    run1_constellation = capture_constellation(
        b"run1",
        save_region,
        label="Save Note",
        intent="click save note",
        row_band_mode=False,
        exclude_dynamic_tokens=False,
        ocr_fn=lambda _png: _words_to_fake_lines(run1_words),
    )

    # Confirm Run 1 captured both static UI and dynamic patient tokens.
    run1_norms = {t.norm_text for t in run1_constellation.tokens}
    assert {"james", "alvarez", "maria", "robert", "elena"}.issubset(run1_norms)
    assert {"clinical", "notes", "action", "cancel"}.issubset(run1_norms)
    assert any(
        t.is_immediate_label and t.norm_text == "action"
        for t in run1_constellation.tokens
    )

    # BEFORE pruning: evaluate Run 3 scenarios (unpruned constellation abstains).
    unpruned_hits = 0
    unpruned_wrong = 0
    for rows in run3_scenarios:
        run3_words, expected_box = _build_clinical_notes_screen(
            rows, include_decoy_save_button=True
        )
        grounder_before = ConstellationGrounder(
            {"click save note": run1_constellation},
            ocr_fn=lambda _png, w=run3_words: _words_to_fake_lines(w),
        )
        hit = grounder_before.locate(b"run3", "click save note", ocr_text="Save Note")
        if hit is not None:
            if _point_in_box(hit.point, expected_box):
                unpruned_hits += 1
            else:
                unpruned_wrong += 1

    assert unpruned_hits == 0
    assert unpruned_wrong == 0

    # Run 2: align against different patients and prune dynamic coincidences.
    run2_words, save_region_run2 = _build_clinical_notes_screen(
        run2_patients, include_decoy_save_button=True
    )
    report = prune_coincidences_from_two_runs(
        run1_constellation,
        run2_words,
        target_region_run2=save_region_run2,
    )

    assert report.pruning_applied is True
    assert report.skipped_reason is None
    assert report.pruned_count == 12
    assert report.kept_count == 4
    assert report.preserved_immediate_labels == ["Action"]

    kept_norms = {t.norm_text for t in report.kept_tokens}
    pruned_norms = {t.norm_text for t in report.pruned_tokens}
    assert kept_norms == {"clinical", "notes", "action", "cancel"}
    assert {"james", "alvarez", "maria", "robert", "chen", "elena", "gomez"}.issubset(
        pruned_norms
    )
    assert report.cleaned_constellation == report.constellation

    # AFTER pruning: evaluate Run 3 scenarios across scales and window shifts.
    pruned_hits = 0
    pruned_wrong = 0
    total_trials = 0
    for rows in run3_scenarios:
        base_words, base_box = _build_clinical_notes_screen(
            rows, include_decoy_save_button=True
        )
        for scale, dx, dy in ((1.0, 0, 0), (1.5, 90, 45)):
            total_trials += 1
            scaled_words = _transform_words(base_words, scale=scale, dx=dx, dy=dy)
            expected_box = _transform_region(base_box, scale=scale, dx=dx, dy=dy)
            grounder_after = ConstellationGrounder(
                {"click save note": report.constellation},
                ocr_fn=lambda _png, w=scaled_words: _words_to_fake_lines(w),
            )
            hit = grounder_after.locate(
                b"run3", "click save note", ocr_text="Save Note"
            )
            assert hit is not None
            if _point_in_box(hit.point, expected_box):
                pruned_hits += 1
            else:
                pruned_wrong += 1

    assert pruned_hits == total_trials == 6
    assert pruned_wrong == 0


def test_pruning_preserves_immediate_field_label_and_survives_run2_scale_shift() -> (
    None
):
    """Immediate field labels remain protected even when Run 2 is scaled and shifted."""
    run1_words = [
        OcrWord(text="Patient Intake", x=30, y=20, width=120, height=16),
        OcrWord(text="James Alvarez", x=30, y=48, width=120, height=16),
        OcrWord(text="Date of Birth", x=30, y=90, width=106, height=16),
        OcrWord(text="MRN10041", x=320, y=90, width=82, height=16),
    ]
    dob_box: Region = (150, 82, 150, 28)
    const1 = capture_constellation(
        b"run1",
        dob_box,
        intent="click dob",
        ocr_fn=lambda _png: _words_to_fake_lines(run1_words),
    )

    run2_base = [
        OcrWord(text="Patient Intake", x=30, y=20, width=120, height=16),
        OcrWord(text="Neil Patel", x=30, y=48, width=90, height=16),
        OcrWord(text="Date of Birth", x=30, y=90, width=106, height=16),
        OcrWord(text="MRN20081", x=320, y=90, width=82, height=16),
    ]
    run2_scaled = _transform_words(run2_base, scale=1.5, dx=120, dy=60)
    dob_box_run2 = _transform_region(dob_box, scale=1.5, dx=120, dy=60)

    report = prune_coincidences_from_two_runs(
        const1,
        run2_scaled,
        target_region_run2=dob_box_run2,
    )
    assert report.pruning_applied is True
    assert set(t.lower() for t in report.preserved_immediate_labels) == {
        "date",
        "of",
        "birth",
    }
    kept_norms = {t.norm_text for t in report.kept_tokens}
    assert {"patient", "intake", "date", "of", "birth"} == kept_norms
    pruned_norms = {t.norm_text for t in report.pruned_tokens}
    assert {"james", "alvarez", "mrn10041"} == pruned_norms


def test_pruning_safe_fallbacks_and_parameter_validation() -> None:
    """Empty or misaligned Run 2 leaves Run 1 untouched instead of wiping it out."""
    run1_words, save_region = _build_clinical_notes_screen(["James Alvarez MRN10041"])
    const1 = capture_constellation(
        b"run1",
        save_region,
        label="Save Note",
        ocr_fn=lambda _png: _words_to_fake_lines(run1_words),
    )

    # Empty Run 2 OCR
    empty_report = prune_coincidences_from_two_runs(
        const1, [], target_region_run2=save_region
    )
    assert empty_report.pruning_applied is False
    assert empty_report.skipped_reason == "empty_run2_ocr"
    assert empty_report.constellation == const1

    # Only target inner text in Run 2 (no surrounding tokens)
    only_inner = prune_coincidences_from_two_runs(
        const1,
        [OcrWord(text="Save Note", x=160, y=214, width=92, height=16)],
        target_region_run2=save_region,
    )
    assert only_inner.pruning_applied is False
    assert only_inner.skipped_reason == "no_surrounding_run2_tokens"
    assert only_inner.constellation == const1

    # Completely unrelated Run 2 screen (0 surviving tokens)
    unrelated_report = prune_coincidences_from_two_runs(
        const1,
        [OcrWord(text="System Settings Logout", x=40, y=30, width=180, height=16)],
        target_region_run2=save_region,
    )
    assert unrelated_report.pruning_applied is False
    assert unrelated_report.skipped_reason == "insufficient_surviving_tokens"
    assert unrelated_report.constellation == const1

    with pytest.raises(ValueError, match="min_surviving_tokens"):
        prune_coincidences_from_two_runs(
            const1, run1_words, target_region_run2=save_region, min_surviving_tokens=0
        )
    with pytest.raises(ValueError, match="min_token_match_score"):
        prune_coincidences_from_two_runs(
            const1,
            run1_words,
            target_region_run2=save_region,
            min_token_match_score=0.0,
        )


# ---------------------------------------------------------------------------
# 2. Incremental PrepareCard Branch Splicing (4-Run Lifecycle)
# ---------------------------------------------------------------------------


def _encode_png(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _render_citrix_before_after_modal(
    prompt_line: str,
    options: Sequence[str],
) -> tuple[bytes, bytes]:
    """Render before/after PNG frames for a synthetic Citrix modal dialog."""
    base = Image.new("RGB", (800, 600), color=(236, 239, 244))
    draw = ImageDraw.Draw(base)
    font = ImageFont.load_default()
    draw.rectangle((40, 60, 760, 540), fill=(255, 255, 255), outline=(180, 190, 205))
    draw.text((64, 92), "Dental Claim Entry", fill=(30, 41, 59), font=font)
    before_png = _encode_png(base)

    after = base.copy()
    adraw = ImageDraw.Draw(after)
    mx, my, mw, mh = 180, 180, 440, 200
    adraw.rectangle(
        (mx, my, mx + mw - 1, my + mh - 1),
        fill=(245, 247, 250),
        outline=(51, 65, 85),
        width=2,
    )
    adraw.text((mx + 20, my + 60), prompt_line, fill=(15, 23, 42), font=font)
    for idx, label in enumerate(options):
        bx = mx + 40 + idx * 180
        adraw.rectangle((bx, my + 132, bx + 140, my + 168), fill=(37, 99, 235))
        adraw.text((bx + 12, my + 144), label, fill=(255, 255, 255), font=font)
    return before_png, _encode_png(after)


def _make_signed_resolution(
    *,
    card_id: str,
    portal_origin: str,
    slot_idx: int,
    chosen_option: str,
    action: str = "approve",
    operator_id: str = "clinic_ops_lead",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": "prepare_signoff_v1",
        "card_id": card_id,
        "portal_origin": portal_origin,
        "action": action,
        "resolution": {
            "card_id": card_id,
            "operator_id": operator_id,
            "slot_bindings": {str(slot_idx): chosen_option},
            "approve_all": False,
            "resolved_at_utc": "2026-11-28T19:00:00Z",
        },
        "merged_bindings": {
            "0": "$member_id_masked",
            str(slot_idx): chosen_option,
        },
        "zero_phi_verified": True,
    }
    payload["payload_sha256"] = compute_resolution_sha256(payload)
    return payload


def test_four_run_incremental_branch_splicing_lifecycle() -> None:
    """4-run lifecycle: happy path -> halt+splice -> $0 auto-resolve -> safe halt on novel modal."""
    table = LivingBranchTable()
    portal_origin = "https://citrix.clinic.org"

    # Track exact lifecycle metrics across all 4 runs.
    human_stops = {"run1": 0, "run2": 0, "run3": 0, "run4": 0}
    auto_resolutions = {"run1": 0, "run2": 0, "run3": 0, "run4": 0}
    wrong_actions = {"run1": 0, "run2": 0, "run3": 0, "run4": 0}
    llm_cost_usd = 0.0

    # --- Run 1: Happy path (no modal -> 0 stops, $0) ---
    assert len(table) == 0
    assert human_stops["run1"] == 0

    # --- Run 2: Unseen "Secondary coverage detected" modal with patient PHI ---
    run2_modal_words = [
        OcrWord(
            text="Secondary coverage detected for Jane Doe (123-45-6789)",
            x=20,
            y=60,
            width=360,
            height=18,
        ),
        OcrWord(text="Continue Anyway", x=48, y=144, width=124, height=18),
        OcrWord(text="Cancel", x=240, y=144, width=60, height=18),
    ]
    run2_options = ["Continue Anyway", "Cancel"]

    # First check branch table: no branch yet -> must halt and emit zero-PHI PrepareCard.
    assert (
        match_branch(
            table,
            modal_ocr_words=run2_modal_words,
            observed_options=run2_options,
            portal_origin=portal_origin,
        )
        is None
    )
    human_stops["run2"] += 1

    before_png, after_png = _render_citrix_before_after_modal(
        "Secondary coverage detected for Jane Doe (123-45-6789)",
        run2_options,
    )
    card = extract_pixel_prepare_card(
        before_png=before_png,
        after_png=after_png,
        portal_origin=portal_origin,
        field_label="Coverage Confirmation",
        card_id="prep_run2_sec_cov_001",
        ocr_fn=lambda _png: run2_modal_words,
        known_phi_values=("Jane Doe",),
        staged_bindings={0: "$member_id_masked"},
    )
    resolution = _make_signed_resolution(
        card_id=card["card_id"],
        portal_origin=portal_origin,
        slot_idx=1,
        chosen_option="Continue Anyway",
    )

    branch = splice_prepare_branch(
        table,
        card=card,
        resolution_payload=resolution,
        modal_ocr_words=run2_modal_words,
        remember_rule=True,
    )
    assert len(table) == 1
    assert branch.chosen_option == "Continue Anyway"
    assert branch.prompt_guard_tokens == ("secondary", "coverage", "detected", "for")
    assert branch.prompt_template == (
        "secondary",
        "coverage",
        "detected",
        "for",
        SLOT_TOKEN,
    )
    # "Jane Doe (123-45-6789)" covered 3 tokens; 2 tokens of slack.
    assert branch.slot_max_tokens == (5,)
    assert branch.option_set == ("cancel", "continue anyway")
    assert branch.allows_redacted_slots is True
    assert branch.remembered is True

    # Strictly zero PHI in the stored branch and serialized table.
    table_json = table.model_dump_json()
    assert "jane" not in table_json.casefold()
    assert "doe" not in table_json.casefold()
    assert "123-45-6789" not in table_json

    # --- Run 3: Same "Secondary coverage detected" modal recurs for a new patient ---
    run3_modal_words = [
        OcrWord(
            text="Secondary coverage detected for Neil Patel (987-65-4321)",
            x=20,
            y=60,
            width=360,
            height=18,
        ),
        OcrWord(text="Continue Anyway", x=48, y=144, width=124, height=18),
        OcrWord(text="Cancel", x=240, y=144, width=60, height=18),
    ]
    run3_match = match_branch(
        table,
        modal_ocr_words=run3_modal_words,
        observed_options=["Continue Anyway", "Cancel"],
        portal_origin=portal_origin,
    )
    assert run3_match is not None
    assert run3_match.branch_id == branch.branch_id
    assert run3_match.chosen_option == "Continue Anyway"
    auto_resolutions["run3"] += 1
    assert human_stops["run3"] == 0
    assert llm_cost_usd == 0.0

    # --- Run 4: Novel / unsafe modals with identical [Continue Anyway, Cancel] buttons ---
    unsafe_run4_modals = [
        (
            "Wrong patient record",
            ["Continue Anyway", "Cancel"],
        ),
        (
            "Coverage terminated for Neil Patel",
            ["Continue Anyway", "Cancel"],
        ),
        (
            "Secondary coverage detected: wrong patient record",
            ["Continue Anyway", "Cancel"],
        ),
        (
            "Secondary coverage NOT detected for Neil Patel",
            ["Continue Anyway", "Cancel"],
        ),
        (
            "Secondary coverage detected for Neil Patel",
            ["Continue Anyway", "Cancel", "Override Policy"],
        ),
        (
            "Secondary coverage detected for Neil Patel",
            ["Continue Anyway"],
        ),
    ]
    for prompt_text, obs_options in unsafe_run4_modals:
        modal_words = [
            OcrWord(text=prompt_text, x=20, y=60, width=360, height=18),
            *[
                OcrWord(text=opt, x=48 + i * 160, y=144, width=120, height=18)
                for i, opt in enumerate(obs_options)
            ],
        ]
        matched = match_branch(
            table,
            modal_ocr_words=modal_words,
            observed_options=obs_options,
            portal_origin=portal_origin,
        )
        if matched is not None:
            wrong_actions["run4"] += 1
        else:
            human_stops["run4"] += 1

    assert wrong_actions == {"run1": 0, "run2": 0, "run3": 0, "run4": 0}
    assert human_stops == {"run1": 0, "run2": 1, "run3": 0, "run4": 6}
    assert auto_resolutions["run3"] == 1


def test_static_modal_branch_requires_exact_prompt_tokens_and_exact_option_set() -> (
    None
):
    """Static modals without redacted PHI require exact structural prompt tokens."""
    table = LivingBranchTable()
    before_png, after_png = _render_citrix_before_after_modal(
        "Secondary coverage detected",
        ["Continue Anyway", "Cancel"],
    )
    modal_words = [
        OcrWord(text="Secondary coverage detected", x=20, y=60, width=220, height=18),
        OcrWord(text="Continue Anyway", x=48, y=144, width=124, height=18),
        OcrWord(text="Cancel", x=240, y=144, width=60, height=18),
    ]
    card = extract_pixel_prepare_card(
        before_png=before_png,
        after_png=after_png,
        portal_origin="https://citrix.clinic.org",
        field_label="Coverage Confirmation",
        card_id="prep_static_001",
        ocr_fn=lambda _png: modal_words,
    )
    resolution = _make_signed_resolution(
        card_id="prep_static_001",
        portal_origin="https://citrix.clinic.org",
        slot_idx=0,
        chosen_option="Continue Anyway",
    )
    branch = splice_prepare_branch(
        table,
        card=card,
        resolution_payload=resolution,
        modal_ocr_words=modal_words,
        remember_rule=True,
    )
    assert branch.allows_redacted_slots is False
    assert branch.prompt_guard_tokens == ("secondary", "coverage", "detected")

    # Matches punctuation/case variants and reordered buttons with same exact option set.
    matched = table.match(
        modal_ocr_words=[
            OcrWord(
                text="Secondary Coverage Detected.", x=20, y=60, width=220, height=18
            ),
            OcrWord(text="Cancel", x=48, y=144, width=60, height=18),
            OcrWord(text="Continue Anyway", x=180, y=144, width=124, height=18),
        ],
        observed_options=["Cancel", "Continue Anyway"],
        portal_origin="https://citrix.clinic.org",
    )
    assert matched is not None
    assert matched.chosen_option == "Continue Anyway"

    # Rejects any extra word on a static modal guard.
    assert (
        match_branch(
            table,
            modal_ocr_words=[
                OcrWord(
                    text="Secondary coverage not detected",
                    x=20,
                    y=60,
                    width=240,
                    height=18,
                ),
            ],
            observed_options=["Continue Anyway", "Cancel"],
            portal_origin="https://citrix.clinic.org",
        )
        is None
    )

    # Portal origin mismatch refuses to fire.
    assert (
        match_branch(
            table,
            modal_ocr_words=modal_words,
            observed_options=["Continue Anyway", "Cancel"],
            portal_origin="https://other-portal.example",
        )
        is None
    )

    # Roundtrip JSON persistence preserves matching behavior.
    restored = LivingBranchTable.model_validate_json(table.model_dump_json())
    assert (
        match_branch(
            restored,
            modal_ocr_words=modal_words,
            observed_options=["Continue Anyway", "Cancel"],
            portal_origin="https://citrix.clinic.org",
        )
        is not None
    )


def test_splice_security_rejects_unsigned_tampered_rejected_or_unremembered() -> None:
    """Unsigned, tampered, mismatched, or rejected resolutions never enter the table."""
    table = LivingBranchTable()
    before_png, after_png = _render_citrix_before_after_modal(
        "Secondary coverage detected",
        ["Continue Anyway", "Cancel"],
    )
    modal_words = [
        OcrWord(text="Secondary coverage detected", x=20, y=60, width=220, height=18),
        OcrWord(text="Continue Anyway", x=48, y=144, width=124, height=18),
        OcrWord(text="Cancel", x=240, y=144, width=60, height=18),
    ]
    card = extract_pixel_prepare_card(
        before_png=before_png,
        after_png=after_png,
        portal_origin="https://citrix.clinic.org",
        field_label="Coverage Confirmation",
        card_id="prep_sec_001",
        ocr_fn=lambda _png: modal_words,
    )
    signed = _make_signed_resolution(
        card_id="prep_sec_001",
        portal_origin="https://citrix.clinic.org",
        slot_idx=0,
        chosen_option="Continue Anyway",
    )

    # 1. Unsigned resolution is refused.
    unsigned = {k: v for k, v in signed.items() if k != "payload_sha256"}
    with pytest.raises(ValueError, match="unsigned"):
        splice_prepare_branch(
            table,
            card=card,
            resolution_payload=unsigned,
            modal_ocr_words=modal_words,
        )

    # 2. Tampered resolution digest is refused.
    tampered = dict(signed)
    tampered["payload_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="digest mismatch"):
        splice_prepare_branch(
            table,
            card=card,
            resolution_payload=tampered,
            modal_ocr_words=modal_words,
        )

    # 3. Mismatched card_id is refused.
    wrong_card_res = _make_signed_resolution(
        card_id="prep_other_card",
        portal_origin="https://citrix.clinic.org",
        slot_idx=0,
        chosen_option="Continue Anyway",
    )
    with pytest.raises(ValueError, match="does not match"):
        splice_prepare_branch(
            table,
            card=card,
            resolution_payload=wrong_card_res,
            modal_ocr_words=modal_words,
        )

    # 4. Rejected operator decision is refused.
    rejected = _make_signed_resolution(
        card_id="prep_sec_001",
        portal_origin="https://citrix.clinic.org",
        slot_idx=0,
        chosen_option="Cancel",
        action="reject",
    )
    with pytest.raises(ValueError, match="rejected"):
        splice_prepare_branch(
            table,
            card=card,
            resolution_payload=rejected,
            modal_ocr_words=modal_words,
        )

    # 5. Choice outside allowed_enum_options is refused.
    bad_choice = _make_signed_resolution(
        card_id="prep_sec_001",
        portal_origin="https://citrix.clinic.org",
        slot_idx=0,
        chosen_option="Force Delete",
    )
    with pytest.raises(ValueError, match="allowed_enum_options"):
        splice_prepare_branch(
            table,
            card=card,
            resolution_payload=bad_choice,
            modal_ocr_words=modal_words,
        )

    # 6. remember_rule=False validates and returns branch without mutating table.
    unremembered = splice_prepare_branch(
        table,
        card=card,
        resolution_payload=signed,
        modal_ocr_words=modal_words,
        remember_rule=False,
    )
    assert isinstance(unremembered, GuardedBranch)
    assert unremembered.remembered is False
    assert len(table) == 0
    assert (
        match_branch(
            table,
            modal_ocr_words=modal_words,
            observed_options=["Continue Anyway", "Cancel"],
            portal_origin="https://citrix.clinic.org",
        )
        is None
    )


def test_match_branch_refuses_ambiguous_multi_branch_or_duplicate_options() -> None:
    """Ambiguous multi-branch hits and duplicate option lists strictly return None."""
    table = LivingBranchTable()
    # Two distinct branches (one static, one redacted-slot) that both match the same prompt.
    branch_static = GuardedBranch(
        branch_id="branch_a",
        portal_origin="https://citrix.clinic.org",
        control_label="Coverage Confirmation",
        prompt_guard_tokens=("secondary", "coverage", "detected"),
        option_set=("cancel", "continue anyway"),
        allowed_options=("Continue Anyway", "Cancel"),
        chosen_option="Continue Anyway",
        allows_redacted_slots=False,
        source_card_id="card_a",
        resolution_digest_sha256="a" * 64,
        operator_id="op_a",
    )
    branch_template = GuardedBranch(
        branch_id="branch_b",
        portal_origin="https://citrix.clinic.org",
        control_label="Coverage Confirmation",
        prompt_guard_tokens=("secondary", "coverage"),
        option_set=("cancel", "continue anyway"),
        allowed_options=("Continue Anyway", "Cancel"),
        chosen_option="Cancel",
        allows_redacted_slots=True,
        prompt_template=("secondary", "coverage", SLOT_TOKEN),
        slot_max_tokens=(3,),
        source_card_id="card_b",
        resolution_digest_sha256="b" * 64,
        operator_id="op_b",
    )
    table.add(branch_static)
    table.add(branch_template)
    assert len(table) == 2

    words = [OcrWord(text="Secondary coverage detected")]
    # Each branch alone matches, so the refusal below is due to ambiguity.
    for branch in (branch_static, branch_template):
        assert (
            match_branch(
                LivingBranchTable(branches=[branch]),
                modal_ocr_words=words,
                observed_options=["Continue Anyway", "Cancel"],
                portal_origin="https://citrix.clinic.org",
            )
            is branch
        )
    assert (
        match_branch(
            table,
            modal_ocr_words=words,
            observed_options=["Continue Anyway", "Cancel"],
            portal_origin="https://citrix.clinic.org",
        )
        is None
    )

    # Duplicate normalized options in observed_options strictly return None.
    single_table = LivingBranchTable(branches=[branch_static])
    assert (
        match_branch(
            single_table,
            modal_ocr_words=words,
            observed_options=["Continue Anyway", "continue anyway"],
            portal_origin="https://citrix.clinic.org",
        )
        is None
    )


# ---------------------------------------------------------------------------
# Regression probes from Grok's #2753 review
# ---------------------------------------------------------------------------

_REMINDER_ORIGIN = "https://portal-a.example"


def _reminder_branch_table() -> tuple[LivingBranchTable, GuardedBranch]:
    """Splice the branch from Grok's probe: guard ``send reminder ...``, Yes/No."""
    table = LivingBranchTable()
    prompt = "Send reminder to Ada Lovelace for upcoming appointment?"
    modal_words = [
        OcrWord(text=prompt, x=20, y=60, width=380, height=18),
        OcrWord(text="Yes", x=48, y=144, width=40, height=18),
        OcrWord(text="No", x=240, y=144, width=30, height=18),
    ]
    before_png, after_png = _render_citrix_before_after_modal(prompt, ["Yes", "No"])
    card = extract_pixel_prepare_card(
        before_png=before_png,
        after_png=after_png,
        portal_origin=_REMINDER_ORIGIN,
        field_label="Appointment Reminder",
        card_id="prep_reminder_001",
        ocr_fn=lambda _png: modal_words,
        known_phi_values=("Ada Lovelace",),
        staged_bindings={0: "$member_id_masked"},
    )
    assert card["unresolved_slots"][0]["reason"] == (
        "Send reminder to <redacted> for upcoming appointment?"
    )
    branch = splice_prepare_branch(
        table,
        card=card,
        resolution_payload=_make_signed_resolution(
            card_id=card["card_id"],
            portal_origin=_REMINDER_ORIGIN,
            slot_idx=1,
            chosen_option="Yes",
        ),
        modal_ocr_words=modal_words,
    )
    assert branch.prompt_template == (
        "send",
        "reminder",
        "to",
        SLOT_TOKEN,
        "for",
        "upcoming",
        "appointment",
    )
    return table, branch


def _reminder_match(
    table: LivingBranchTable, prompt: str, origin: str | None
) -> GuardedBranch | None:
    return match_branch(
        table,
        modal_ocr_words=[
            OcrWord(text=prompt, x=20, y=60, width=420, height=18),
            OcrWord(text="Yes", x=48, y=144, width=40, height=18),
            OcrWord(text="No", x=240, y=144, width=30, height=18),
        ],
        observed_options=["Yes", "No"],
        portal_origin=origin,
    )


@pytest.mark.parametrize(
    ("prompt", "origin", "auto_answers"),
    [
        (
            "Send reminder to Ada Lovelace for upcoming appointment?",
            _REMINDER_ORIGIN,
            True,
        ),
        (
            "Send reminder to Ada Lovelace for upcoming appointment? "
            "Patient is deceased.",
            _REMINDER_ORIGIN,
            False,
        ),
        (
            "Send reminder to Ada Lovelace for upcoming appointment "
            "cancellation and billing balance?",
            _REMINDER_ORIGIN,
            False,
        ),
        (
            "Send reminder to Ada Lovelace for upcoming appointment?",
            "https://portal-b.example",
            False,
        ),
        ("Send reminder to Ada Lovelace for upcoming appointment?", None, False),
        ("Send reminder to Ada Lovelace for upcoming appointment?", "  ", False),
    ],
)
def test_grok_probe_reminder_modal_auto_answers_only_the_approved_wording(
    prompt: str, origin: str | None, auto_answers: bool
) -> None:
    table, branch = _reminder_branch_table()
    matched = _reminder_match(table, prompt, origin)
    if auto_answers:
        assert matched is branch
        assert matched.chosen_option == "Yes"
    else:
        assert matched is None


@pytest.mark.parametrize(
    ("prompt", "auto_answers"),
    [
        # Another patient's name fills the slot.
        ("Send reminder to Grace Hopper for upcoming appointment?", True),
        ("Send reminder to Mary Ann Hopper for upcoming appointment?", True),
        # Meaning-changing words outside the slot, anywhere in the prompt.
        ("Do not send reminder to Grace Hopper for upcoming appointment?", False),
        ("Send reminder to Grace Hopper for upcoming deletion appointment?", False),
        ("Send reminder to Grace Hopper for unpaid upcoming appointment?", False),
        ("Send reminder to Grace Hopper for upcoming appointment pending?", False),
        ("Send final reminder to Grace Hopper for upcoming appointment?", False),
        # Dropped literal words also halt.
        ("Send reminder to Grace Hopper for appointment?", False),
        ("Send reminder Grace Hopper for upcoming appointment?", False),
        # The slot may not be empty, over-long, or carry a hazard token.
        ("Send reminder to for upcoming appointment?", False),
        (
            "Send reminder to Grace Brewster Murray Hopper Jr for upcoming "
            "appointment?",
            False,
        ),
        ("Send reminder to Grace Hopper cancelled for upcoming appointment?", False),
    ],
)
def test_redacted_slot_is_the_only_place_wording_may_vary(
    prompt: str, auto_answers: bool
) -> None:
    table, branch = _reminder_branch_table()
    # "Ada Lovelace" covered 2 tokens when spliced; the slot allows 4.
    assert branch.slot_max_tokens == (4,)
    matched = _reminder_match(table, prompt, _REMINDER_ORIGIN)
    assert (matched is branch) is auto_answers


def test_splice_refuses_modal_that_does_not_match_redacted_reason() -> None:
    prompt = "Send reminder to Ada Lovelace for upcoming appointment?"
    before_png, after_png = _render_citrix_before_after_modal(prompt, ["Yes", "No"])
    card_words = [
        OcrWord(text=prompt, x=20, y=60, width=380, height=18),
        OcrWord(text="Yes", x=48, y=144, width=40, height=18),
        OcrWord(text="No", x=240, y=144, width=30, height=18),
    ]
    card = extract_pixel_prepare_card(
        before_png=before_png,
        after_png=after_png,
        portal_origin=_REMINDER_ORIGIN,
        field_label="Appointment Reminder",
        card_id="prep_reminder_002",
        ocr_fn=lambda _png: card_words,
        known_phi_values=("Ada Lovelace",),
        staged_bindings={0: "$member_id_masked"},
    )
    drifted_words = [
        OcrWord(
            text="Send reminder to Ada Lovelace for upcoming appointment? "
            "Patient is deceased.",
            x=20,
            y=60,
            width=420,
            height=18,
        ),
        *card_words[1:],
    ]
    table = LivingBranchTable()
    with pytest.raises(ValueError, match="token for token"):
        splice_prepare_branch(
            table,
            card=card,
            resolution_payload=_make_signed_resolution(
                card_id=card["card_id"],
                portal_origin=_REMINDER_ORIGIN,
                slot_idx=1,
                chosen_option="Yes",
            ),
            modal_ocr_words=drifted_words,
        )
    assert len(table) == 0


@dataclass(frozen=True)
class _ProbeLine:
    text: str
    region: Region
    confidence: float = 0.99


_ROW_PITCH = 40
_ADA = ("Lovelace, Ada", "1961-03-14")
_BYRON = ("Byron, George", "1960-01-01")
_HOPPER = ("Hopper, Grace", "1967-11-07")
_TURING = ("Turing, Alan", "1954-06-23")
_CURIE = ("Curie, Marie", "1867-11-07")


def _patient_table(rows: Sequence[tuple[str, str]]) -> list[_ProbeLine]:
    """The #2749 table: title, header, ``<name> <dob> Active Delete`` rows."""
    lines = [
        _ProbeLine("Patient Directory", (20, 20, 180, 18)),
        _ProbeLine("Name", (20, 80, 60, 18)),
        _ProbeLine("DOB", (220, 80, 40, 18)),
        _ProbeLine("Status", (360, 80, 60, 18)),
        _ProbeLine("Action", (480, 80, 60, 18)),
    ]
    for idx, (name, dob) in enumerate(rows):
        y = 120 + idx * _ROW_PITCH
        lines += [
            _ProbeLine(name, (20, y, 150, 18)),
            _ProbeLine(dob, (220, y, 90, 18)),
            _ProbeLine("Active", (360, y, 60, 18)),
            _ProbeLine("Delete", (480, y, 60, 18)),
        ]
    return lines


def _delete_button(row: int) -> Region:
    return (474, 120 + row * _ROW_PITCH - 4, 72, 26)


def _as_words(lines: Sequence[_ProbeLine]) -> list[OcrWord]:
    return [
        OcrWord(
            text=line.text,
            x=line.region[0],
            y=line.region[1],
            width=line.region[2],
            height=line.region[3],
        )
        for line in lines
    ]


def _locate_delete(constellation, live: Sequence[_ProbeLine]):
    grounder = ConstellationGrounder(
        {"delete": constellation}, ocr_fn=lambda _png: list(live)
    )
    return grounder.locate(b"live", "delete", ocr_text=None)


@pytest.mark.parametrize("exclude_dynamic_tokens", [False, True])
@pytest.mark.parametrize(
    ("run2_rows", "run2_target_row"),
    [
        # Grok's probe: a correct Run 2 for a different patient, list shifted.
        ([_CURIE, _TURING, _BYRON, _HOPPER], 1),
        ([_TURING, _ADA, _BYRON, _HOPPER], 0),
        ([_BYRON, _HOPPER, _TURING], 2),
    ],
)
def test_grok_probe_shifted_rows_never_keep_other_patients_or_raise_wrong_row(
    exclude_dynamic_tokens: bool,
    run2_rows: list[tuple[str, str]],
    run2_target_row: int,
) -> None:
    recorded = _patient_table([_ADA, _BYRON, _HOPPER])
    constellation = capture_constellation(
        b"run1",
        _delete_button(0),
        label="Delete",
        intent="delete",
        exclude_dynamic_tokens=exclude_dynamic_tokens,
        ocr_fn=lambda _png: recorded,
    )
    report = prune_coincidences_from_two_runs(
        constellation,
        _as_words(_patient_table(run2_rows)),
        target_region_run2=_delete_button(run2_target_row),
    )
    # The runs disagree on which row the step means: refuse, never report the
    # other patients' DOBs as static.
    assert report.pruning_applied is False
    assert report.skipped_reason == "row_identity_changed"
    assert report.constellation == constellation
    assert report.pruned_tokens == []

    ada_in_row_1 = _patient_table([_BYRON, _ADA, _HOPPER])
    ada_absent = _patient_table([_BYRON, _HOPPER, _TURING])
    before_row_1 = _locate_delete(constellation, ada_in_row_1)
    after_row_1 = _locate_delete(report.constellation, ada_in_row_1)
    assert after_row_1 is not None
    assert _point_in_box(after_row_1.point, _delete_button(1))
    assert before_row_1 is not None
    assert after_row_1.confidence <= before_row_1.confidence
    assert _locate_delete(report.constellation, ada_absent) is None


def test_shifted_rows_same_patient_prunes_other_rows_and_keeps_own_row() -> None:
    recorded = _patient_table([_ADA, _BYRON, _HOPPER])
    constellation = capture_constellation(
        b"run1",
        _delete_button(0),
        label="Delete",
        intent="delete",
        exclude_dynamic_tokens=False,
        ocr_fn=lambda _png: recorded,
    )
    recorded_norms = {t.norm_text for t in constellation.tokens}
    assert {"1960-01-01", "1967-11-07", "ada", "lovelace"}.issubset(recorded_norms)

    # Run 2 deletes Ada again; the list shifted so other patients sit at the
    # recorded offsets of the old rows.
    report = prune_coincidences_from_two_runs(
        constellation,
        _as_words(_patient_table([_CURIE, _ADA, _BYRON, _HOPPER])),
        target_region_run2=_delete_button(1),
    )
    assert report.pruning_applied is True
    kept = {t.norm_text for t in report.kept_tokens}
    pruned = {t.norm_text for t in report.pruned_tokens}
    # Other patients' DOBs are never static, even where a shifted row lines up.
    assert {"1960-01-01", "1967-11-07"}.issubset(pruned)
    assert not {"1960-01-01", "1967-11-07", "byron", "hopper"} & kept
    # The target row's own cells remain its identity.
    assert {"ada", "lovelace", "1961-03-14"}.issubset(kept)

    ada_in_row_1 = _patient_table([_BYRON, _ADA, _HOPPER])
    hit = _locate_delete(report.constellation, ada_in_row_1)
    assert hit is not None
    assert _point_in_box(hit.point, _delete_button(1))
    assert (
        _locate_delete(report.constellation, _patient_table([_BYRON, _HOPPER, _TURING]))
        is None
    )


def _patient_table_icon_only(rows: Sequence[tuple[str, str]]) -> list[_ProbeLine]:
    """Same table as ``_patient_table`` with Delete and Action text removed."""
    lines = [
        _ProbeLine("Patient Directory", (20, 20, 180, 18)),
        _ProbeLine("Name", (20, 80, 60, 18)),
        _ProbeLine("DOB", (220, 80, 40, 18)),
        _ProbeLine("Status", (360, 80, 60, 18)),
    ]
    for idx, (name, dob) in enumerate(rows):
        y = 120 + idx * _ROW_PITCH
        lines += [
            _ProbeLine(name, (20, y, 150, 18)),
            _ProbeLine(dob, (220, y, 90, 18)),
            _ProbeLine("Active", (360, y, 60, 18)),
        ]
    return lines


@pytest.mark.parametrize("exclude_dynamic_tokens", [False, True])
@pytest.mark.parametrize(
    ("run2_rows", "run2_target_row"),
    [
        ([_CURIE, _TURING, _BYRON, _HOPPER], 1),
        ([_TURING, _ADA, _BYRON, _HOPPER], 0),
        ([_BYRON, _HOPPER, _TURING], 2),
        ([_TURING], 0),
    ],
)
def test_grok_probe_icon_only_shifted_rows_never_click_wrong_patient(
    exclude_dynamic_tokens: bool,
    run2_rows: list[tuple[str, str]],
    run2_target_row: int,
) -> None:
    """Icon-only row actions (label=None) keep row identity and never click row 0."""
    recorded = _patient_table_icon_only([_ADA, _BYRON, _HOPPER])
    constellation = capture_constellation(
        b"run1",
        _delete_button(0),
        label=None,
        intent="delete",
        exclude_dynamic_tokens=exclude_dynamic_tokens,
        ocr_fn=lambda _png: recorded,
    )
    report = prune_coincidences_from_two_runs(
        constellation,
        _as_words(_patient_table_icon_only(run2_rows)),
        target_region_run2=_delete_button(run2_target_row),
    )
    assert report.pruning_applied is False
    assert report.skipped_reason in {
        "row_identity_changed",
        "no_row_identity_surviving",
    }
    assert report.constellation == constellation
    assert report.pruned_tokens == []

    # (a) When Ada moves to row 1, replay never clicks row 0 (hits row 1 or abstains).
    ada_in_row_1 = _patient_table_icon_only([_BYRON, _ADA, _HOPPER])
    hit_moved = _locate_delete(report.constellation, ada_in_row_1)
    if hit_moved is not None:
        assert not _point_in_box(hit_moved.point, _delete_button(0))
        assert _point_in_box(hit_moved.point, _delete_button(1))

    # (b) When Ada is absent, replay strictly abstains (0 wrong clicks).
    ada_absent = _patient_table_icon_only([_BYRON, _HOPPER, _TURING])
    assert _locate_delete(report.constellation, ada_absent) is None


def test_icon_only_shifted_rows_same_patient_prunes_other_rows_and_keeps_own_row() -> (
    None
):
    """Icon-only row action targeting the same patient on a shifted row prunes siblings."""
    recorded = _patient_table_icon_only([_ADA, _BYRON, _HOPPER])
    constellation = capture_constellation(
        b"run1",
        _delete_button(0),
        label=None,
        intent="delete",
        exclude_dynamic_tokens=False,
        ocr_fn=lambda _png: recorded,
    )
    report = prune_coincidences_from_two_runs(
        constellation,
        _as_words(_patient_table_icon_only([_CURIE, _ADA, _BYRON, _HOPPER])),
        target_region_run2=_delete_button(1),
    )
    assert report.pruning_applied is True
    kept = {t.norm_text for t in report.kept_tokens}
    pruned = {t.norm_text for t in report.pruned_tokens}
    assert {"1960-01-01", "1967-11-07"}.issubset(pruned)
    assert not {"1960-01-01", "1967-11-07", "byron", "hopper"} & kept
    assert {"ada", "lovelace", "1961-03-14"}.issubset(kept)

    ada_in_row_1 = _patient_table_icon_only([_BYRON, _ADA, _HOPPER])
    hit = _locate_delete(report.constellation, ada_in_row_1)
    assert hit is not None
    assert _point_in_box(hit.point, _delete_button(1))
    assert (
        _locate_delete(
            report.constellation,
            _patient_table_icon_only([_BYRON, _HOPPER, _TURING]),
        )
        is None
    )


def test_repeated_rows_refuse_pruning_when_no_own_row_identity_survives() -> None:
    """Repeated rows with only constant own-row tokens refuse pruning."""
    lines = [
        _ProbeLine("Status Queue", (20, 20, 140, 18)),
        _ProbeLine("Status", (360, 80, 60, 18)),
        _ProbeLine("Active", (360, 120, 60, 18)),
        _ProbeLine("Delete", (480, 120, 60, 18)),
        _ProbeLine("Active", (360, 160, 60, 18)),
        _ProbeLine("Delete", (480, 160, 60, 18)),
    ]
    constellation = capture_constellation(
        b"run1",
        _delete_button(0),
        label="Delete",
        intent="delete",
        exclude_dynamic_tokens=False,
        ocr_fn=lambda _png: lines,
    )
    report = prune_coincidences_from_two_runs(
        constellation,
        _as_words(lines),
        target_region_run2=_delete_button(1),
    )
    assert report.pruning_applied is False
    assert report.skipped_reason == "no_row_identity_surviving"
    assert report.constellation == constellation
