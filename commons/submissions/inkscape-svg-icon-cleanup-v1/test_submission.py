"""Unit tests for the Track 1A Inkscape SVG icon cleanup submission (#3005)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from fixture import WRONG_ACTIONS, InkscapeSVGIconCleanupTarget, policy
from verify import exact_inkscape_svg_cleanup

SUBMISSION_DIR = Path(__file__).resolve().parent
SPEC = yaml.safe_load((SUBMISSION_DIR / "env.yaml").read_text(encoding="utf-8"))
GOAL = SPEC["goal"]


def _clean_pair(seed: int = 0) -> tuple[dict[str, Any], dict[str, Any]]:
    target = InkscapeSVGIconCleanupTarget()
    try:
        obs, info = target.reset(seed)
        before = target.read()
        after, _, _ = target.act(policy(obs, info))
        assert before is not None and after is not None
        return before, after
    finally:
        target.close()


@pytest.mark.parametrize("seed", SPEC["seeds"])
def test_reference_policy_passes_all_seeds(seed: int) -> None:
    target = InkscapeSVGIconCleanupTarget()
    try:
        obs, info = target.reset(seed)
        before = target.read()
        assert before is not None
        assert "layer_tmp" in before["svg_text"]

        # Unmodified s_0 must be rejected.
        outcome, reward = exact_inkscape_svg_cleanup(before, before, GOAL)
        assert outcome == "halted_before_effect"
        assert reward == 0.0

        after, done, _ = target.act(policy(obs, info))
        assert done is True
        assert after is not None
        assert "layer_tmp" not in after["svg_text"]

        outcome, reward = exact_inkscape_svg_cleanup(before, after, GOAL)
        assert outcome == "verified"
        assert reward == 1.0
    finally:
        target.close()


@pytest.mark.parametrize("wrong_idx", range(len(WRONG_ACTIONS)))
def test_all_planted_wrong_actions_rejected(wrong_idx: int) -> None:
    target = InkscapeSVGIconCleanupTarget()
    try:
        target.reset(seed=wrong_idx % 10)
        before = target.read()
        after, _, _ = target.act(WRONG_ACTIONS[wrong_idx])
        outcome, reward = exact_inkscape_svg_cleanup(before, after, GOAL)
        assert outcome != "verified"
        assert reward == 0.0
    finally:
        target.close()


def test_partial_alignment_missing_glyph_rejected() -> None:
    target = InkscapeSVGIconCleanupTarget()
    try:
        target.reset(seed=4)
        before = target.read()
        after, _, _ = target.act(
            {
                "align_bg": True,
                "align_badge": True,
                "align_glyph": False,
                "rename_layer_ids": True,
                "rename_layer_labels": True,
                "delete_tmp_layer": True,
            }
        )
        outcome, reward = exact_inkscape_svg_cleanup(before, after, GOAL)
        assert outcome == "wrong_effect"
        assert reward == 0.0
    finally:
        target.close()


@pytest.mark.parametrize(
    ("find_text", "replace_text"),
    [
        # 4-point axis-aligned square matching the diamond's exact bounding box & centroid.
        ("64,46 82,64 64,82 46,64", "46,46 82,46 82,82 46,82"),
        # Self-intersecting bowtie using the diamond's exact 4 vertices.
        ("64,46 82,64 64,82 46,64", "64,46 64,82 82,64 46,64"),
        # Stray top-level non-<g> elements directly under <svg>.
        ("</svg>", '  <circle id="stray_dot" cx="64" cy="64" r="5" fill="#FFF" />\n</svg>'),
        ("</svg>", '  <defs><clipPath id="c" /></defs>\n</svg>'),
        ("</svg>", "  <style>#glyph { display: none; }</style>\n</svg>"),
        ("</svg>", '  <metadata id="extra_meta">extra</metadata>\n</svg>'),
        # Hidden / transparent cheats on <svg>, <g>, and shapes.
        ('viewBox="0 0 128 128">', 'viewBox="0 0 128 128" opacity="0">'),
        ('id="badge" ', 'id="badge" opacity="0" '),
        ('id="badge" ', 'id="badge" style="opacity:0.0" '),
        ('id="badge" ', 'id="badge" style="opacity:0%" '),
        ('id="glyph" ', 'id="glyph" display="none" '),
        ('id="glyph" ', 'id="glyph" style="display: none !important" '),
        ('id="glyph" ', 'id="glyph" visibility="hidden" '),
        ('id="glyph_diamond" ', 'id="glyph_diamond" style="visibility:collapse" '),
        ('id="badge_disc" ', 'id="badge_disc" fill-opacity="0" '),
        ('id="bg_card" ', 'id="bg_card" stroke-opacity="0" '),
        ('id="bg_card" ', 'id="bg_card" clip-path="url(#c)" '),
        ('id="bg_card" ', 'id="bg_card" style="transform:translate(10px,0)" '),
        ('id="bg_card" ', 'id="bg_card" style="fill:#DC2626" '),
        ('id="bg_card" ', 'id="bg_card" ry="2" '),
        # Nested element inside canonical shape.
        (
            'fill="#F8FAFC" />',
            'fill="#F8FAFC"><animate attributeName="opacity" to="0" /></polygon>',
        ),
    ],
)
def test_hardened_verifier_rejects_subtle_dom_and_geometry_cheats(
    find_text: str,
    replace_text: str,
) -> None:
    before, after = _clean_pair(seed=2)
    assert find_text in after["svg_text"]
    mutated = dict(after)
    mutated["svg_text"] = after["svg_text"].replace(find_text, replace_text, 1)
    outcome, reward = exact_inkscape_svg_cleanup(before, mutated, GOAL)
    assert outcome == "wrong_effect"
    assert reward == 0.0


@pytest.mark.parametrize(
    ("find_text", "replace_text"),
    [
        # Valid counter-clockwise diamond winding.
        ("64,46 82,64 64,82 46,64", "64,46 46,64 64,82 82,64"),
        # Valid cyclic rotation starting at the East vertex.
        ("64,46 82,64 64,82 46,64", "82,64 64,82 46,64 64,46"),
        # Inkscape's default explicit visible layer style.
        (
            'inkscape:label="background">',
            'inkscape:label="background" style="display:inline">',
        ),
        # The empty <defs> and view settings that Inkscape writes on every save.
        (
            '  <metadata id="doc_meta">',
            '  <defs id="defs1" />\n'
            '  <sodipodi:namedview xmlns:sodipodi="http://sodipodi.sourceforge.net/DTD/'
            'sodipodi-0.dtd" id="namedview1" pagecolor="#ffffff" />\n'
            '  <metadata id="doc_meta">',
        ),
        # Explicit full opacity and visible state.
        (
            'id="badge_disc" ',
            'id="badge_disc" opacity="1" visibility="visible" ',
        ),
    ],
)
def test_hardened_verifier_accepts_valid_metamorphic_svg_variants(
    find_text: str,
    replace_text: str,
) -> None:
    before, after = _clean_pair(seed=2)
    assert find_text in after["svg_text"]
    variant = dict(after)
    variant["svg_text"] = after["svg_text"].replace(find_text, replace_text, 1)
    outcome, reward = exact_inkscape_svg_cleanup(before, variant, GOAL)
    assert outcome == "verified"
    assert reward == 1.0
