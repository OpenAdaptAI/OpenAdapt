"""Opt-in reproducible compile (``compile_recording(reproducible_seed=...)``).

A synthetic recording compiled twice with the same seed gives the same content
digest, even when the two recordings carry different random ids and times.
Without a seed every compile gets fresh random salts, so salted hashes of
screen text cannot be linked across bundles.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openadapt_flow.compiler import compile_recording
from openadapt_flow.compiler.compile import REPRODUCIBLE_CREATED_AT
from openadapt_flow.runtime import identity_template, render_scale
from openadapt_flow.runtime.layout_drift import FINGERPRINT_ASSET
from tests.test_compiler import blank, draw_button, draw_text, write_frame

SEED = b"test-reproducible-seed"


@pytest.fixture(autouse=True)
def _no_external_salt(monkeypatch):
    monkeypatch.delenv(identity_template.IDENTITY_SALT_ENV, raising=False)


def _recording(root: Path, recording_id: str, created_at: str) -> Path:
    rec = root / f"rec-{recording_id}"
    (rec / "frames").mkdir(parents=True)
    before = blank()
    # A row: name | priority | [Open] button, so the click gets an identity
    # band (the identity-template salt) and landmarks (the fingerprint salt).
    draw_text(before, 40, 430, "Jane Sample")
    draw_text(before, 400, 430, "High")
    draw_button(before, 560, 400, 160, 48, "Open")
    after = before.copy()
    draw_text(after, 420, 244, "Patient Chart Overview")
    write_frame(rec, 0, "before", before)
    write_frame(rec, 0, "after", after)
    (rec / "events.jsonl").write_text(
        json.dumps({"i": 0, "kind": "click", "x": 640, "y": 424, "t": 1.0}) + "\n"
    )
    (rec / "meta.json").write_text(
        json.dumps(
            {
                "id": recording_id,
                "created_at": created_at,
                "viewport": [1280, 800],
                "app_url": "http://x/",
                "params": {},
            }
        )
    )
    return rec


def _compile(tmp_path: Path, tag: str, recording: Path, **kwargs):
    bundle = tmp_path / f"bundle-{tag}"
    workflow = compile_recording(recording, bundle, name="repro", **kwargs)
    manifest = json.loads((bundle / "manifest.json").read_text())
    return workflow, bundle, manifest["content_digest"]


def _salts(workflow, bundle: Path) -> tuple[set[str], str]:
    identity = {
        step.anchor.identity_template.salt
        for step in workflow.steps
        if step.anchor is not None and step.anchor.identity_template is not None
    }
    # Read the asset the way the compiler wrote it: sealed under the default
    # at-rest policy, plain only when the suite opts out.
    from openadapt_flow import sealed_set

    fingerprint = bundle / FINGERPRINT_ASSET
    scale = ""
    if sealed_set.is_file(fingerprint):
        scale = json.loads(sealed_set.read_text(fingerprint)).get("scale_landmarks", {})
        scale = scale.get("salt", "") if isinstance(scale, dict) else ""
    return identity, scale


def test_seeded_salt_is_stable_and_shaped_like_a_random_one():
    salt = identity_template.new_salt_hex(SEED, purpose="identity")
    assert salt == identity_template.new_salt_hex(SEED, purpose="identity")
    assert len(salt) == len(identity_template.new_salt_hex()) == 32
    bytes.fromhex(salt)
    assert salt != identity_template.new_salt_hex(SEED, purpose="scale-landmarks")
    assert salt != identity_template.new_salt_hex(b"other", purpose="identity")
    assert render_scale.new_salt_hex(SEED) == render_scale.new_salt_hex(SEED)
    assert render_scale.new_salt_hex(SEED) != salt


def test_unseeded_salts_stay_random():
    assert identity_template.new_salt_hex() != identity_template.new_salt_hex()
    assert render_scale.new_salt_hex() != render_scale.new_salt_hex()


def test_external_salt_still_wins_over_a_seed(monkeypatch):
    monkeypatch.setenv(identity_template.IDENTITY_SALT_ENV, "operator-secret")
    assert identity_template.new_salt_hex(SEED) == ""
    assert render_scale.new_salt_hex(SEED) == ""


@pytest.mark.parametrize("seed", [b"", "a string"])
def test_bad_seed_is_refused(seed):
    with pytest.raises(ValueError):
        identity_template.new_salt_hex(seed)  # type: ignore[arg-type]


def test_same_seed_gives_the_same_digest(tmp_path):
    first = _recording(tmp_path, "a" * 32, "2026-07-06T10:00:00+00:00")
    second = _recording(tmp_path, "b" * 32, "2026-07-06T10:05:00+00:00")
    wf1, b1, d1 = _compile(tmp_path, "1", first, reproducible_seed=SEED)
    wf2, b2, d2 = _compile(tmp_path, "2", second, reproducible_seed=SEED)

    assert d1 == d2
    assert wf1.created_at == wf2.created_at == REPRODUCIBLE_CREATED_AT
    assert wf1.recording_id == wf2.recording_id
    assert wf1.recording_id not in {"a" * 32, "b" * 32}
    assert len(wf1.recording_id) == 32
    identity1, scale1 = _salts(wf1, b1)
    assert identity1, "the fixture must exercise the identity-template salt"
    assert scale1, "the fixture must exercise the layout-fingerprint salt"
    assert (identity1, scale1) == _salts(wf2, b2)


def test_no_seed_keeps_fresh_salts_and_the_recording_id(tmp_path):
    recording = _recording(tmp_path, "c" * 32, "2026-07-06T10:00:00+00:00")
    wf1, b1, d1 = _compile(tmp_path, "1", recording)
    wf2, b2, d2 = _compile(tmp_path, "2", recording)

    assert d1 != d2
    assert wf1.recording_id == "c" * 32
    assert wf1.created_at != REPRODUCIBLE_CREATED_AT
    identity1, scale1 = _salts(wf1, b1)
    identity2, scale2 = _salts(wf2, b2)
    assert identity1 and identity1.isdisjoint(identity2)
    assert scale1 and scale1 != scale2


def test_different_seeds_give_different_digests(tmp_path):
    recording = _recording(tmp_path, "d" * 32, "2026-07-06T10:00:00+00:00")
    _, _, d1 = _compile(tmp_path, "1", recording, reproducible_seed=SEED)
    _, _, d2 = _compile(tmp_path, "2", recording, reproducible_seed=b"other")
    assert d1 != d2
