from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import types
import typing
import zipfile
from pathlib import Path
from typing import Any, Optional

import httpx
import jsonschema
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from PIL import Image, ImageDraw

from openadapt_flow import hosted, privacy
from openadapt_flow.compiler import compile_recording
from openadapt_flow.compiler.codegen import render_workflow_py
from openadapt_flow.ir import (
    ActionKind,
    Anchor,
    BackendHints,
    Postcondition,
    PostconditionKind,
    Step,
    StructuralLocator,
    Workflow,
)
from openadapt_flow.policy import lint_workflow
from openadapt_flow.runtime.replayer import Replayer
from openadapt_flow.sanitized_artifact import (
    APPROVAL_NAME,
    MANIFEST_NAME,
    SanitizationError,
    _bundle_string_is_structural,
    _review_content_length,
    _valid_review_host,
    add_manual_image_redaction,
    add_manual_text_redaction,
    approve_derivative,
    approved_archive_path,
    build_ingest_manifest,
    load_and_verify_derivative,
    load_valid_approval,
    materialize_approved_derivative,
    render_review_html,
    sanitize_artifact,
)


class FakeScrubber:
    def sanitization_config(self):
        return {}

    def scrub_text(self, text: str, is_separated: bool = False) -> str:
        return text.replace("Jane Doe", "[PERSON]").replace("MRN-123", "[MRN]")

    def scrub_image(self, image, fill_color=None):
        # Tests verify the image handler and exact-byte lifecycle. Detection
        # geometry belongs to openadapt-privacy's own provider tests.
        return image


class SyntaxHostileScrubber:
    """Model current Presidio false positives on serialized runtime data."""

    def sanitization_config(self):
        return {}

    def scrub_text(self, text: str, is_separated: bool = False) -> str:
        if text.startswith("<") and text.endswith(">"):
            return text
        if text in {"created_at", "steps"}:
            return "<ORGANIZATION>"
        text = re.sub(r'"https?://[^\"]+"', "<URL>", text)
        if text.startswith(("http://", "https://")):
            return "<URL>"
        if text == "0000_after":
            return "<DATE_TIME>"
        text = text.replace("1280", "<DATE_TIME>")
        text = re.sub(r"2026-07-16T[0-9:.+-]+", "<DATE_TIME>", text)
        text = text.replace(".png", "_<URL>g")
        text = text.replace("Jane Doe", "<PERSON>")
        if re.fullmatch(r"[0-9a-f]{32}", text):
            return "<ORGANIZATION>"
        return text

    def scrub_image(self, image, fill_color=None):
        return image


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (
            ("qualification", "cases", 0, "results", 0, "evidence", 0, "sha256"),
            "a" * 64,
        ),
        (("steps", 0, "id"), "step_000"),
        (("qualification", "identity_policies", "step_000", "step_id"), "step_000"),
        (("qualification", "project_id"), "f6d239d0-0b5e-440f-b794-bbe69cc01115"),
        (
            ("qualification", "environment", "environment_observer_id"),
            "backend:openadapt_flow.backends.playwright_backend.PlaywrightBackend",
        ),
        (("steps", 0, "anchor", "landmarks", 0, "relation"), "left_of"),
        (
            ("steps", 4, "anchor", "identity_template", "punctuation_body_keys", "2"),
            "c8f8346efd9dd8de",
        ),
    ],
)
def test_bundle_machine_contract_strings_are_not_sent_to_phi_ner(path, value):
    assert _bundle_string_is_structural(path, value)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        # Free text in the salted-hash slot is still scrubbed.
        (
            ("steps", 4, "anchor", "identity_template", "punctuation_body_keys", "2"),
            "Jane Doe",
        ),
        # Only token-index keys hold hashes.
        (
            (
                "steps",
                4,
                "anchor",
                "identity_template",
                "punctuation_body_keys",
                "name",
            ),
            "c8f8346efd9dd8de",
        ),
        # A short hex string is not the hash shape.
        (
            ("steps", 4, "anchor", "identity_template", "punctuation_body_keys", "2"),
            "c8f8",
        ),
    ],
)
def test_punctuation_body_keys_allow_only_the_hash_shape(path, value):
    assert not _bundle_string_is_structural(path, value)


@pytest.fixture(autouse=True)
def _scrubber(tmp_path, monkeypatch):
    privacy.set_text_scrubber(FakeScrubber())
    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path / "home"))
    monkeypatch.delenv(hosted.DESTINATION_KIND_ENV, raising=False)
    monkeypatch.delenv(hosted.TRUSTED_HOSTS_ENV, raising=False)
    yield
    privacy.reset_scrubbers()


def _png() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(out, format="PNG")
    return out.getvalue()


def _recording(tmp_path: Path) -> Path:
    source = tmp_path / "recording"
    (source / "frames").mkdir(parents=True)
    (source / "meta.json").write_text('{"patient":"Jane Doe"}', encoding="utf-8")
    (source / "events.jsonl").write_text('{"text":"MRN-123"}\n', encoding="utf-8")
    (source / "frames" / "before.png").write_bytes(_png())
    return source


class _RuntimeBackend:
    def read_modal(self) -> None:
        """This synthetic screen has no dialogs or banners."""
        return None

    def __init__(self):
        self.actions: list[tuple[str, str]] = []
        self.value = ""

    @property
    def viewport(self):
        return (8, 8)

    def screenshot(self):
        return _png()

    def type_text(self, value):
        self.actions.append(("type", value))
        self.value += value

    def focused_text_value(self):
        return self.value

    def click(self, x, y, *, double=False):
        raise AssertionError("type-only parameter test must not click")

    def press(self, key):
        raise AssertionError("type-only parameter test must not press")

    def scroll(self, dx, dy):
        raise AssertionError("type-only parameter test must not scroll")


class _RuntimeVision:
    def wait_settled(self, backend, **kwargs):
        return backend.screenshot()

    def pixels_changed(self, before, after, *, region=None, **kwargs):
        return True

    def ocr(self, png, *, region=None):
        return []


def test_derivative_inventory_rescan_and_original_immutable(tmp_path):
    source = _recording(tmp_path)
    before = {
        p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()
    }
    dest = tmp_path / "sanitized"

    manifest = sanitize_artifact(source, dest, kind="recording")

    assert manifest["coverage_complete"] is True
    assert manifest["source_file_count"] == manifest["processed_file_count"] == 3
    assert {entry["verification"] for entry in manifest["files"]} == {
        "stable-second-pass"
    }
    assert manifest["runtime_semantics_validated"] is False
    assert manifest["trusted_boundary_required_at_runtime"] is True
    assert "Jane Doe" not in (dest / "meta.json").read_text()
    assert "MRN-123" not in (dest / "events.jsonl").read_text()
    assert before == {
        p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()
    }
    assert (
        load_and_verify_derivative(dest)["derivative_tree_sha256"]
        == manifest["derivative_tree_sha256"]
    )


def test_recording_json_scrubbing_preserves_syntax_and_scalar_types(tmp_path):
    privacy.set_text_scrubber(SyntaxHostileScrubber())
    source = tmp_path / "recording"
    frames = source / "frames"
    frames.mkdir(parents=True)
    (source / "meta.json").write_text(
        json.dumps(
            {
                "id": "c770c8bdbb6c4864a5e29eec19f4bafd",
                "created_at": "2026-07-16T01:38:54.430400+00:00",
                "viewport": [1280, 800],
                "app_url": "https://the-internet.herokuapp.com/key_presses",
                "params": {"Jane Doe": "Jane Doe"},
                "secret_params": [],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (source / "events.jsonl").write_text(
        json.dumps(
            {
                "i": 0,
                "kind": "key",
                "key": "Enter",
                "url_before": "https://the-internet.herokuapp.com/key_presses",
                "title_before": "The Internet",
                "pages_before": 1,
                "url_after": "https://the-internet.herokuapp.com/key_presses",
                "title_after": "The Internet",
                "pages_after": 1,
                "t": 0.809,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    before = Image.new("RGB", (320, 200), "white")
    after = before.copy()
    ImageDraw.Draw(after).rectangle((100, 70, 220, 130), fill="black")
    before.save(frames / "0000_before.png", format="PNG")
    after.save(frames / "0000_after.png", format="PNG")

    destination = tmp_path / "sanitized"
    sanitize_artifact(source, destination, kind="recording")
    sanitized_meta = json.loads((destination / "meta.json").read_text())
    sanitized_event = json.loads((destination / "events.jsonl").read_text())

    assert sanitized_meta["viewport"] == [1280, 800]
    assert "created_at" in sanitized_meta
    assert sanitized_meta["app_url"] == "<URL>"
    assert sanitized_meta["params"] == {"<PERSON>": "<PERSON>"}
    assert sanitized_event["url_before"] == "<URL>"
    assert sanitized_event["url_after"] == "<URL>"
    assert (destination / "frames" / "0000_before.png").is_file()
    assert (destination / "frames" / "0000_after.png").is_file()
    approve_derivative(destination, source=source, reviewer="privacy-reviewer")
    workflow = compile_recording(
        destination, tmp_path / "bundle", name="sanitized-enter"
    )
    assert workflow.steps[0].expect
    assert not any(
        issue.code == "vacuous_postcondition"
        for issue in lint_workflow(workflow).findings
    )


def test_zero_phi_bundle_preserves_exact_executable_bytes(tmp_path):
    privacy.set_text_scrubber(SyntaxHostileScrubber())
    bundle = tmp_path / "bundle"
    template = bundle / "templates" / "step_000_expect.png"
    template.parent.mkdir(parents=True)
    template.write_bytes(_png())
    workflow = Workflow(
        name="public-enter-qualification",
        recording_id="c770c8bdbb6c4864a5e29eec19f4bafd",
        viewport=(1280, 800),
        steps=[
            Step(
                id="step_000",
                intent="press Enter",
                action=ActionKind.KEY,
                key="Enter",
                expect=[
                    Postcondition(
                        kind=PostconditionKind.REGION_STABLE,
                        region=(0, 0, 8, 8),
                        phash="0000000000000000",
                        template="templates/step_000_expect.png",
                    )
                ],
            )
        ],
    )
    workflow.save(bundle)
    (bundle / "workflow.py").write_text(render_workflow_py(workflow), encoding="utf-8")
    source_bytes = {
        path.relative_to(bundle): path.read_bytes()
        for path in bundle.rglob("*")
        if path.is_file()
    }

    destination = tmp_path / "sanitized"
    manifest = sanitize_artifact(bundle, destination, kind="bundle")

    assert manifest["execution_semantics"] == "preserved"
    assert {
        rel: (destination / rel).read_bytes() for rel in source_bytes
    } == source_bytes
    approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")
    Workflow.load(destination)


def test_phi_bearing_canonical_bundle_is_scrubbed_resealed_and_loadable(tmp_path):
    bundle = tmp_path / "bundle"
    template = bundle / "templates" / "step_000.png"
    template.parent.mkdir(parents=True)
    template.write_bytes(_png())
    workflow = Workflow(
        name="Jane Doe intake",
        recording_id="c770c8bdbb6c4864a5e29eec19f4bafd",
        viewport=(8, 8),
        backend_hints=BackendHints(
            backend="citrix",
            rdp_window="wfica32",
            rdp_window_title="Jane Doe - Appointments",
            rdp_readiness_text="MRN-123",
        ),
        steps=[
            Step(
                id="step_000",
                intent="open Jane Doe",
                action=ActionKind.CLICK,
                anchor=Anchor(
                    template="templates/step_000.png",
                    region=(0, 0, 8, 8),
                    click_point=(4, 4),
                    structural=StructuralLocator(
                        selector="button[data-patient='Jane Doe']",
                        role="button",
                        name="Jane Doe",
                    ),
                ),
                expect=[
                    Postcondition(
                        kind=PostconditionKind.REGION_STABLE,
                        region=(0, 0, 8, 8),
                        phash="0000000000000000",
                        template="templates/step_000.png",
                    )
                ],
            )
        ],
    )
    workflow.save(bundle)
    (bundle / "workflow.py").write_text(render_workflow_py(workflow), encoding="utf-8")
    source_digest = Workflow.load(bundle).manifest.content_digest

    destination = tmp_path / "sanitized"
    manifest = sanitize_artifact(bundle, destination, kind="bundle")

    assert manifest["execution_semantics"] == "not-preserved"
    text_bytes = b"".join(
        path.read_bytes()
        for path in destination.rglob("*")
        if path.is_file() and path.suffix in {".json", ".py"}
    )
    assert b"Jane Doe" not in text_bytes
    assert b"MRN-123" not in text_bytes
    assert Workflow.load(destination).steps[0].anchor is not None
    assert (
        Workflow.load(destination).manifest.provenance.sanitized_from_digest
        == source_digest
    )
    sanitized_hints = Workflow.load(destination).backend_hints
    assert sanitized_hints is not None
    assert sanitized_hints.rdp_window_title == "[PERSON] - Appointments"
    assert sanitized_hints.rdp_readiness_text == "[MRN]"
    approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")


def test_manual_redactions_invalidate_approval_and_reapproval_is_deterministic(
    tmp_path,
):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    first = approve_derivative(dest, source=source, reviewer="alice")
    first_bytes = approved_archive_path(dest).read_bytes()
    assert load_valid_approval(dest)["reviewer"] == "alice"
    with zipfile.ZipFile(approved_archive_path(dest)) as archive:
        embedded = json.loads(archive.read(MANIFEST_NAME))
    assert embedded["approval_verification"] == {
        "verified_at": first["verification"]["verified_at"],
        "method": "full-stable-rescan",
        "file_count": len(embedded["files"]),
        "unresolved": 0,
    }

    add_manual_text_redaction(dest, "meta.json", "[PERSON]", "[REDACTED]")
    assert "approval_verification" not in load_and_verify_derivative(dest)
    assert not (dest / APPROVAL_NAME).exists()
    assert not approved_archive_path(dest).exists()
    with pytest.raises(SanitizationError, match="not been approved"):
        load_valid_approval(dest)
    second = approve_derivative(dest, source=source, reviewer="alice")
    assert second["approved_derivative_sha256"] != first["approved_derivative_sha256"]
    assert approved_archive_path(dest).read_bytes() != first_bytes

    # Re-approving unchanged content produces byte-identical archive output.
    second_bytes = approved_archive_path(dest).read_bytes()
    approve_derivative(dest, source=source, reviewer="bob")
    assert approved_archive_path(dest).read_bytes() == second_bytes


def test_approval_rescan_rejects_phi_introduced_by_manual_replacement(tmp_path):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    add_manual_text_redaction(dest, "meta.json", "[PERSON]", "Jane Doe")
    with pytest.raises(SanitizationError, match="remaining identifier"):
        approve_derivative(dest, source=source, reviewer="alice")


def test_approval_rescan_rejects_manual_replacement_that_breaks_json(tmp_path):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    add_manual_text_redaction(dest, "meta.json", "[PERSON]", 'bad"json')
    with pytest.raises(SanitizationError, match="structured artifact invalid"):
        approve_derivative(dest, source=source, reviewer="alice")


_DUPLICATE_KEY_JSON = '{"x": "SENSITIVE_VALUE", "x": 1}'


@pytest.mark.parametrize("suffix", [".json", ".jsonl"])
def test_a_repeated_json_key_is_refused_before_scrubbing(tmp_path, suffix):
    """``json.loads`` keeps only the last value of a repeated key, so the
    hidden string was never scrubbed and the unchanged original bytes were
    published with it."""
    from openadapt_flow.sanitized_artifact import _scrub_structured_text

    with pytest.raises(SanitizationError, match="duplicate JSON object key"):
        _scrub_structured_text(
            _DUPLICATE_KEY_JSON + "\n",
            suffix=suffix,
            scrubber=FakeScrubber(),
            redactions=[],
            rel=f"meta{suffix}",
            kind="recording",
            path_map={},
            known_paths=set(),
        )
    source = _recording(tmp_path)
    (source / f"extra{suffix}").write_text(_DUPLICATE_KEY_JSON + "\n", encoding="utf-8")
    destination = tmp_path / "sanitized"
    with pytest.raises(SanitizationError, match="duplicate JSON object key"):
        sanitize_artifact(source, destination, kind="recording")
    if destination.exists():
        assert all(
            b"SENSITIVE_VALUE" not in data for data in _tree(destination).values()
        )


def test_approval_rescan_refuses_a_repeated_json_key(tmp_path):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    # The parsed object ({"patient": 1, "note": "ok"}) scrubs to itself, so
    # only the repeated key shows the hidden value.
    add_manual_text_redaction(
        dest, "meta.json", "[PERSON]", 'SENSITIVE_VALUE","patient":1,"note":"ok'
    )
    assert '"SENSITIVE_VALUE","patient":1' in (dest / "meta.json").read_text(
        encoding="utf-8"
    )
    with pytest.raises(SanitizationError, match="duplicate JSON object key"):
        approve_derivative(dest, source=source, reviewer="alice")


def test_approval_rejects_source_changed_after_sanitization(tmp_path):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    (source / "meta.json").write_text('{"patient":"another patient"}')

    with pytest.raises(SanitizationError, match="Original source changed"):
        approve_derivative(dest, source=source, reviewer="alice")


def test_manual_image_rectangle_and_tamper_detection(tmp_path):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    add_manual_image_redaction(dest, "frames/before.png", x=1, y=1, width=3, height=3)
    approve_derivative(dest, source=source, reviewer="alice")
    (dest / "meta.json").write_text("tampered", encoding="utf-8")
    with pytest.raises(SanitizationError, match="changed|inventoried"):
        load_valid_approval(dest)


def test_derivative_symlink_substitution_is_refused(tmp_path):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    original = dest / "meta.json"
    outside = tmp_path / "outside.json"
    outside.write_bytes(original.read_bytes())
    original.unlink()
    try:
        original.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")
    with pytest.raises(SanitizationError, match="symlink"):
        approve_derivative(dest, source=source, reviewer="alice")


@pytest.mark.parametrize("rel", ["../../outside.txt", "/tmp/outside.txt"])
def test_manual_redaction_path_traversal_cannot_modify_outside(tmp_path, rel):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    outside = tmp_path / "outside.txt"
    outside.write_text("Jane Doe")
    with pytest.raises(SanitizationError, match="authorized"):
        add_manual_text_redaction(dest, rel, "Jane Doe")
    assert outside.read_text() == "Jane Doe"


def test_review_host_and_content_length_guards():
    assert _valid_review_host("127.0.0.1:43121", 43121)
    assert _valid_review_host("localhost:43121", 43121)
    assert not _valid_review_host("evil.example:43121", 43121)
    assert not _valid_review_host(None, 43121)
    assert _review_content_length("0") == 0
    assert _review_content_length("1000000") == 1_000_000
    for value in (None, "abc", "-1", "1000001"):
        with pytest.raises(SanitizationError, match="Content-Length|length"):
            _review_content_length(value)


def test_ingest_envelope_binds_approved_archive(tmp_path):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    approval = approve_derivative(dest, source=source, reviewer="alice")

    envelope = build_ingest_manifest(dest)

    archive = approved_archive_path(dest)
    assert envelope["schema"] == "openadapt.sanitization/v1"
    assert envelope["artifact"]["kind"] == "recording"
    assert (
        envelope["artifact"]["sha256"]
        == hashlib.sha256(archive.read_bytes()).hexdigest()
    )
    assert envelope["artifact"]["size_bytes"] == archive.stat().st_size
    assert envelope["artifact"]["execution_semantics"] == (
        "requires-parameterization-validation"
    )
    assert envelope["artifact"]["runtime_semantics_validated"] is False
    assert envelope["artifact"]["trusted_boundary_required_at_runtime"] is True
    assert envelope["coverage"] == {
        "complete": True,
        "media_types": ["image", "text"],
    }
    assert envelope["findings"] == {"unresolved": 0}
    assert envelope["approval"]["method"] == "human"
    assert approval["verification"]["source_tree_verified"] is True
    assert (
        envelope["approval"]["artifact_sha256"]
        == approval["approved_derivative_sha256"]
    )


def test_automatic_ingest_approval_requires_and_uses_policy_signing_key(
    tmp_path, monkeypatch
):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    approve_derivative(
        dest, source=source, reviewer="policy:outbound-phi-v1", automatic=True
    )
    with pytest.raises(SanitizationError, match="POLICY_KEY_ID"):
        build_ingest_manifest(dest)

    key = b"k" * 32
    monkeypatch.setenv("OPENADAPT_SANITIZATION_POLICY_KEY_ID", "phi-policy-2026-01")
    monkeypatch.setenv(
        "OPENADAPT_SANITIZATION_POLICY_KEY", base64.b64encode(key).decode()
    )
    envelope = build_ingest_manifest(dest)
    assert envelope["approval"]["method"] == "policy"
    assert envelope["approval"]["policy_key_id"] == "phi-policy-2026-01"
    assert re.fullmatch(r"[a-f0-9]{64}", envelope["approval"]["policy_signature"])


def test_local_viewer_is_self_contained_and_warns_about_residual_risk(tmp_path):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")

    page = render_review_html(source, dest, "csrf-token")

    assert "127.0.0.1" in page
    assert "loads no remote assets" in page
    assert "Automated scrubbing can miss" in page
    assert "Add text redaction" in page
    assert "Add rectangle" in page
    assert "Approve exact derivative hash" in page
    assert "https://" not in page

    (source / "meta.json").write_text('{"patient":"changed"}')
    with pytest.raises(SanitizationError, match="Original source changed"):
        render_review_html(source, dest, "csrf-token")


def test_phi_bearing_source_name_is_not_stored_raw(tmp_path):
    source = _recording(tmp_path)
    named = tmp_path / "Jane Doe"
    source.rename(named)
    dest = tmp_path / "sanitized"
    manifest = sanitize_artifact(named, dest, kind="recording")
    assert "source_display_name" not in manifest
    assert len(manifest["source_name_sha256"]) == 64
    assert "Jane Doe" not in (dest / MANIFEST_NAME).read_text()


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("recording.sqlite", b"SQLite format 3\x00Jane Doe"),
        ("capture.mp4", b"video-Jane Doe"),
        ("dictation.wav", b"audio-Jane Doe"),
        ("nested.zip", b"PK\x03\x04Jane Doe"),
        ("payload.bin", b"unknown-Jane Doe"),
    ],
)
def test_unsupported_database_media_archive_and_unknown_never_claim_coverage(
    tmp_path, name, data
):
    source = _recording(tmp_path)
    (source / name).write_bytes(data)
    dest = tmp_path / "sanitized"

    with pytest.raises(SanitizationError, match=name):
        sanitize_artifact(source, dest, kind="recording")

    assert not (dest / MANIFEST_NAME).exists()


def test_nested_archive_is_detected_by_content_and_never_traversed_or_copied(tmp_path):
    source = _recording(tmp_path)
    nested = source / "looks-safe.txt"
    with zipfile.ZipFile(nested, "w") as zf:
        zf.writestr("deep/patient.txt", "Jane Doe")
    dest = tmp_path / "sanitized"
    with pytest.raises(SanitizationError, match="ZIP/archive"):
        sanitize_artifact(source, dest, kind="recording")
    assert not dest.exists()


def test_database_magic_cannot_bypass_policy_with_text_extension(tmp_path):
    source = _recording(tmp_path)
    (source / "looks-safe.txt").write_bytes(b"SQLite format 3\x00Jane Doe")
    with pytest.raises(SanitizationError, match="SQLite database"):
        sanitize_artifact(source, tmp_path / "sanitized", kind="recording")


def test_bundle_transform_marks_runtime_semantics_invalid(tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "workflow.json").write_text('{"patient":"Jane Doe"}')
    dest = tmp_path / "sanitized"
    manifest = sanitize_artifact(bundle, dest, kind="bundle")
    assert manifest["execution_semantics"] == "not-preserved"
    assert manifest["runtime_semantics_validated"] is False


def test_unchanged_bundle_is_privacy_stable_but_not_runtime_validated(tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "workflow.json").write_text('{"patient":"[PERSON]"}')

    manifest = sanitize_artifact(bundle, tmp_path / "sanitized", kind="bundle")

    assert manifest["execution_semantics"] == "preserved"
    assert manifest["runtime_semantics_validated"] is False
    assert manifest["trusted_boundary_required_at_runtime"] is True


def test_compiled_template_bundle_preserves_exact_verified_image_bytes(tmp_path):
    """A no-op privacy pass must not re-encode load-bearing template evidence."""
    source = tmp_path / "recording"
    frames = source / "frames"
    frames.mkdir(parents=True)

    before = Image.new("RGB", (320, 200), "white")
    draw = ImageDraw.Draw(before)
    draw.rectangle((90, 70, 230, 130), outline="black", width=4)
    after = before.copy()
    ImageDraw.Draw(after).rectangle((250, 20, 290, 50), fill="green")
    before.save(frames / "0000_before.png", format="PNG")
    after.save(frames / "0000_after.png", format="PNG")
    (source / "events.jsonl").write_text(
        json.dumps({"i": 0, "kind": "click", "x": 160, "y": 100, "t": 1.0}) + "\n"
    )
    (source / "meta.json").write_text(
        json.dumps(
            {
                "id": "template-recording",
                "created_at": "2026-07-15T00:00:00+00:00",
                "viewport": [320, 200],
                "app_url": "http://example.test/",
                "params": {},
            }
        )
    )

    recording = tmp_path / "recording-sanitized"
    sanitize_artifact(source, recording, kind="recording")
    approve_derivative(recording, source=source, reviewer="alice")
    bundle = tmp_path / "bundle"
    compile_recording(recording, bundle, name="template-workflow")
    bundle_images = sorted(
        path for path in bundle.rglob("*") if path.suffix.lower() == ".png"
    )
    assert bundle_images, "non-empty click recording must compile template evidence"
    original_bytes = {
        path.relative_to(bundle): path.read_bytes() for path in bundle_images
    }

    derivative = tmp_path / "bundle-sanitized"
    manifest = sanitize_artifact(bundle, derivative, kind="bundle")

    assert manifest["execution_semantics"] == "preserved"
    assert {
        rel: (derivative / rel).read_bytes() for rel in original_bytes
    } == original_bytes


def test_parameterized_sanitized_recording_compiles_and_injects_runtime_value(tmp_path):
    """Privacy approval is distinct from runtime semantics, but a simple
    placeholder-aware TYPE recording remains usable after sanitization."""
    source = tmp_path / "recording"
    source.mkdir()
    (source / "meta.json").write_text(
        json.dumps(
            {
                "id": "rec-1",
                "created_at": "2026-07-15T00:00:00+00:00",
                "viewport": [8, 8],
                "params": {"patient": "Jane Doe"},
            }
        )
    )
    (source / "events.jsonl").write_text(
        json.dumps(
            {
                "i": 0,
                "kind": "type",
                "text": "Jane Doe",
                "param": "patient",
                "t": 1.0,
            }
        )
        + "\n"
    )
    derivative = tmp_path / "sanitized"
    manifest = sanitize_artifact(source, derivative, kind="recording")
    approve_derivative(derivative, source=source, reviewer="alice")
    assert manifest["execution_semantics"] == "requires-parameterization-validation"

    bundle = tmp_path / "bundle"
    compile_recording(derivative, bundle, name="patient-search")
    at_rest = b"".join(
        path.read_bytes()
        for path in [*derivative.rglob("*"), *bundle.rglob("*")]
        if path.is_file()
    )
    assert b"Jane Doe" not in at_rest
    assert b"Bob" not in at_rest

    backend = _RuntimeBackend()
    report = Replayer(backend, vision=_RuntimeVision()).run(
        Workflow.load(bundle),
        params={"patient": "Bob"},
        bundle_dir=bundle,
        run_dir=tmp_path / "run",
    )
    assert report.success is True
    assert backend.actions == [("type", "Bob")]
    assert report.params == {"patient": "Bob"}
    # Runtime PHI belongs in the trusted run boundary, not the design artifact.
    assert "Bob" in (tmp_path / "run" / "report.json").read_text()


def test_destination_policy_is_explicit_and_independent_of_lane(monkeypatch):
    with pytest.raises(hosted.HostedError, match="no recognized trust"):
        hosted.resolve_destination_policy("https://control.customer.test")
    with pytest.raises(hosted.HostedError, match="allowlist"):
        hosted.resolve_destination_policy(
            "https://control.customer.test", destination_kind="customer-managed"
        )
    policy = hosted.resolve_destination_policy(
        "https://control.customer.test",
        destination_kind="customer-managed",
        trusted_hosts=["https://control.customer.test"],
    )
    assert policy.kind == "customer-managed"
    assert policy.trusted is True
    with pytest.raises(hosted.HostedError, match="requires HTTPS"):
        hosted.resolve_destination_policy(
            "http://control.customer.test",
            destination_kind="customer-managed",
            trusted_hosts=["http://control.customer.test"],
        )


def test_byoc_phi_mode_can_upload_exact_approved_sanitized_bytes(tmp_path, monkeypatch):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    approve_derivative(dest, source=source, reviewer="privacy-officer")
    expected = approved_archive_path(dest).read_bytes()
    captured: dict = {}

    def post(url, **kwargs):
        # The upload file is a private verified snapshot, not this mutable path.
        approved_archive_path(dest).write_bytes(b"unapproved replacement")
        captured["url"] = url
        captured["archive"] = kwargs["files"]["file"][1].read()
        captured["data"] = kwargs["data"]
        envelope = json.loads(kwargs["data"]["sanitization_manifest"])
        return httpx.Response(
            201,
            json={
                "ingest": {
                    "workflow_id": None,
                    "artifact_ingest_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    "kind": "recording",
                    "artifact_sha256": envelope["artifact"]["sha256"],
                    "status": "needs_parameterization",
                }
            },
        )

    monkeypatch.setattr(httpx, "post", post)
    result = hosted.push(
        dest,
        kind="recording",
        deployment_kind="byoc",
        phi_mode=True,
        destination_kind="customer-managed",
        trusted_hosts=["https://control.customer.test"],
        host="https://control.customer.test",
        token="token",
    )

    assert result["uploaded"] is True
    assert result["destination_kind"] == "customer-managed"
    assert captured["archive"] == expected
    envelope = json.loads(captured["data"]["sanitization_manifest"])
    assert envelope["artifact"]["sha256"] == hashlib.sha256(expected).hexdigest()


def test_push_refuses_archive_replaced_after_approval_before_snapshot(
    tmp_path, monkeypatch
):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    approve_derivative(dest, source=source, reviewer="privacy-officer")
    real_snapshot = hosted._verified_archive_snapshot

    def replace_then_snapshot(archive_path, *, expected_sha256):
        archive_path.write_bytes(b"Jane Doe unapproved replacement")
        return real_snapshot(archive_path, expected_sha256=expected_sha256)

    monkeypatch.setattr(hosted, "_verified_archive_snapshot", replace_then_snapshot)
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *args, **kwargs: pytest.fail("changed bytes must not egress"),
    )

    with pytest.raises(hosted.HostedError, match="changed before upload"):
        hosted.push(dest, host=hosted.DEFAULT_HOST, token="token")


def test_upload_filename_and_workflow_name_do_not_leak_phi(tmp_path, monkeypatch):
    source = _recording(tmp_path)
    dest = tmp_path / "Jane Doe sanitized"
    sanitize_artifact(source, dest, kind="recording")
    approve_derivative(dest, source=source, reviewer="privacy-officer")
    captured: dict = {}

    def post(url, **kwargs):
        captured.update(kwargs)
        envelope = json.loads(kwargs["data"]["sanitization_manifest"])
        return httpx.Response(
            201,
            json={
                "ingest": {
                    "workflow_id": None,
                    "artifact_ingest_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    "kind": "recording",
                    "artifact_sha256": envelope["artifact"]["sha256"],
                    "status": "needs_parameterization",
                }
            },
        )

    monkeypatch.setattr(httpx, "post", post)
    hosted.push(dest, name="Jane Doe intake", host=hosted.DEFAULT_HOST, token="token")
    filename = captured["files"]["file"][0]
    assert "Jane Doe" not in filename
    assert "Jane Doe" not in captured["data"]["name"]
    assert captured["data"]["name"] == "[PERSON] intake"


def test_raw_push_creates_derivative_and_pauses_for_review(tmp_path, monkeypatch):
    source = _recording(tmp_path)
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("must not upload"))

    result = hosted.push(
        source,
        kind="recording",
        deployment_kind="regulated",
        destination_kind="customer-managed",
        trusted_hosts=["https://control.customer.test"],
        host="https://control.customer.test",
        token="token",
    )

    assert result["pending_review"] is True
    assert result["review_action"] == "review_sanitized"
    assert result["original_path"] == str(source)
    assert "review_command" not in result
    assert re.fullmatch(r"[a-f0-9]{64}", result["review_id"])
    assert result["review_id"] != result["local_binding"]["derivative_tree_sha256"]
    assert result["local_binding"] == {
        "source_tree_sha256": result["local_binding"]["source_tree_sha256"],
        "derivative_tree_sha256": result["local_binding"]["derivative_tree_sha256"],
        "approved_archive_sha256": None,
        "sanitization_policy": "outbound-phi-v2",
    }
    assert Path(result["sanitized_path"], MANIFEST_NAME).is_file()
    assert source.name not in Path(result["sanitized_path"]).name
    again = hosted.push(
        source,
        kind="recording",
        deployment_kind="regulated",
        destination_kind="customer-managed",
        trusted_hosts=["https://control.customer.test"],
        host="https://control.customer.test",
        token="token",
    )
    assert again["sanitized_path"] == result["sanitized_path"]
    assert again["review_id"] == result["review_id"]


def test_changed_bundle_is_not_uploaded_as_executable(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "workflow.json").write_text('{"patient":"Jane Doe"}')
    dest = tmp_path / "sanitized"
    sanitize_artifact(bundle, dest, kind="bundle")
    approve_derivative(dest, source=bundle, reviewer="alice")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("must not upload"))

    with pytest.raises(hosted.HostedError, match="runtime-validation attestation"):
        hosted.push(dest, kind="bundle", host=hosted.DEFAULT_HOST, token="token")


def test_push_kind_must_match_reviewed_manifest(tmp_path, monkeypatch):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    approve_derivative(dest, source=source, reviewer="alice")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("must not upload"))
    with pytest.raises(hosted.HostedError, match="does not match"):
        hosted.push(dest, kind="bundle", host=hosted.DEFAULT_HOST, token="token")


def test_schema_files_are_valid_json():
    root = Path(__file__).resolve().parents[1] / "schemas"
    for name in (
        "sanitized-artifact-manifest-v1.json",
        "sanitized-artifact-approval-v1.json",
        "sanitization-ingest-v1.json",
        "runtime-validation-attestation-v1.json",
        "runtime-validation-attestation-v2.json",
        "runtime-validation-attestation-v3.json",
        "push-result-v1.json",
    ):
        schema = json.loads((root / name).read_text())
        assert schema["$schema"].endswith("2020-12/schema")


def test_emitted_manifest_approval_and_ingest_envelope_match_published_schemas(
    tmp_path,
):
    root = Path(__file__).resolve().parents[1] / "schemas"
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    manifest = sanitize_artifact(source, dest, kind="recording")
    approval = approve_derivative(dest, source=source, reviewer="alice")
    envelope = build_ingest_manifest(dest)
    instances = {
        "sanitized-artifact-manifest-v1.json": manifest,
        "sanitized-artifact-approval-v1.json": approval,
        "sanitization-ingest-v1.json": envelope,
    }
    for name, instance in instances.items():
        jsonschema.Draft202012Validator(json.loads((root / name).read_text())).validate(
            instance
        )


def _approved_recording(tmp_path: Path) -> tuple[Path, dict, Path]:
    """Approve a recording derivative and return it with its archive."""
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    approval = approve_derivative(dest, source=source, reviewer="alice")
    return dest, approval, approved_archive_path(dest)


def test_unzipping_an_approved_archive_alone_yields_an_unapproved_derivative(tmp_path):
    """The archive cannot carry the approval computed over its own bytes."""
    dest, _, archive = _approved_recording(tmp_path)
    with zipfile.ZipFile(archive) as zf:
        assert APPROVAL_NAME not in zf.namelist()

    elsewhere = tmp_path / "elsewhere" / "recording"
    elsewhere.mkdir(parents=True)
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(elsewhere)
    (elsewhere.parent / "recording.approved.zip").write_bytes(archive.read_bytes())

    assert load_and_verify_derivative(elsewhere)["kind"] == "recording"
    with pytest.raises(SanitizationError, match="not been approved"):
        load_valid_approval(elsewhere)


def test_materialize_approved_restores_the_unchanged_approval_gate(tmp_path):
    dest, approval, archive = _approved_recording(tmp_path)
    record = tmp_path / "approval.json"
    record.write_text(json.dumps(approval), encoding="utf-8")
    out = tmp_path / "elsewhere" / "recording"

    materialized = materialize_approved_derivative(
        archive,
        approval=record,
        destination=out,
        expected_archive_sha256=approval["approved_derivative_sha256"],
    )

    assert materialized == approval
    assert load_valid_approval(out) == approval
    assert (out / APPROVAL_NAME).is_file()
    assert approved_archive_path(out).read_bytes() == archive.read_bytes()
    assert {
        str(path.relative_to(out))
        for path in out.rglob("*")
        if path.is_file() and path.name != APPROVAL_NAME
    } == {
        MANIFEST_NAME,
        "meta.json",
        "events.jsonl",
        str(Path("frames") / "before.png"),
    }


def test_materialize_approved_accepts_the_persisted_ingest_envelope(tmp_path):
    """A cloud deployment persists the envelope, not the approval file."""
    dest, approval, archive = _approved_recording(tmp_path)
    envelope = build_ingest_manifest(dest)
    record = tmp_path / "envelope.json"
    record.write_text(json.dumps(envelope), encoding="utf-8")
    out = tmp_path / "elsewhere" / "recording"

    materialized = materialize_approved_derivative(
        archive, approval=record, destination=out
    )

    assert materialized["reviewer"] == approval["reviewer"] == "alice"
    assert materialized["approved_at"] == approval["approved_at"]
    assert materialized["automatic"] is False
    assert (
        materialized["approved_derivative_sha256"]
        == approval["approved_derivative_sha256"]
    )
    assert load_valid_approval(out)["reviewer"] == "alice"


def test_materialized_recording_gives_compile_its_source_provenance(tmp_path):
    """The runner built a bundle with null provenance from a bare archive."""
    source = tmp_path / "recording"
    frames = source / "frames"
    frames.mkdir(parents=True)
    before = Image.new("RGB", (320, 200), "white")
    ImageDraw.Draw(before).rectangle((90, 70, 230, 130), outline="black", width=4)
    after = before.copy()
    ImageDraw.Draw(after).rectangle((250, 20, 290, 50), fill="green")
    before.save(frames / "0000_before.png", format="PNG")
    after.save(frames / "0000_after.png", format="PNG")
    (source / "events.jsonl").write_text(
        json.dumps({"i": 0, "kind": "click", "x": 160, "y": 100, "t": 1.0}) + "\n"
    )
    (source / "meta.json").write_text(
        json.dumps(
            {
                "id": "materialized-recording",
                "created_at": "2026-07-15T00:00:00+00:00",
                "viewport": [320, 200],
                "app_url": "http://example.test/",
                "params": {},
            }
        )
    )
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    approval = approve_derivative(dest, source=source, reviewer="alice")

    bare = tmp_path / "bare" / "recording"
    bare.mkdir(parents=True)
    with zipfile.ZipFile(approved_archive_path(dest)) as zf:
        zf.extractall(bare)
    bare_workflow = compile_recording(bare, tmp_path / "bare-bundle", name="bare")
    assert bare_workflow.manifest is not None
    assert bare_workflow.manifest.provenance.source_recording_sha256 is None

    out = tmp_path / "elsewhere" / "recording"
    record = tmp_path / "approval.json"
    record.write_text(json.dumps(build_ingest_manifest(dest)), encoding="utf-8")
    materialize_approved_derivative(
        approved_archive_path(dest), approval=record, destination=out
    )
    workflow = compile_recording(out, tmp_path / "bundle", name="materialized")

    assert workflow.manifest is not None
    assert (
        workflow.manifest.provenance.source_recording_sha256
        == approval["approved_derivative_sha256"]
    )


def test_materialize_approved_refuses_a_tampered_archive(tmp_path):
    dest, approval, archive = _approved_recording(tmp_path)
    record = tmp_path / "approval.json"
    record.write_text(json.dumps(approval), encoding="utf-8")
    tampered = tmp_path / "tampered.approved.zip"
    with zipfile.ZipFile(archive) as src, zipfile.ZipFile(tampered, "w") as dst:
        for info in src.infolist():
            payload = src.read(info.filename)
            if info.filename == "events.jsonl":
                payload = b'{"text":"substituted"}\n'
            dst.writestr(info, payload)

    with pytest.raises(SanitizationError):
        materialize_approved_derivative(
            tampered, approval=record, destination=tmp_path / "out"
        )
    assert not (tmp_path / "out" / APPROVAL_NAME).exists()


def test_materialize_approved_refuses_an_unexpected_archive_digest(tmp_path):
    dest, approval, archive = _approved_recording(tmp_path)
    record = tmp_path / "approval.json"
    record.write_text(json.dumps(approval), encoding="utf-8")

    with pytest.raises(SanitizationError, match="expected sha256"):
        materialize_approved_derivative(
            archive,
            approval=record,
            destination=tmp_path / "out",
            expected_archive_sha256="0" * 64,
        )
    assert not (tmp_path / "out").exists() or not any((tmp_path / "out").iterdir())


def test_materialize_approved_refuses_an_approval_for_another_artifact(tmp_path):
    dest, approval, archive = _approved_recording(tmp_path)
    other = dict(approval)
    other["approved_derivative_sha256"] = "f" * 64
    record = tmp_path / "approval.json"
    record.write_text(json.dumps(other), encoding="utf-8")

    with pytest.raises(SanitizationError, match="archive"):
        materialize_approved_derivative(
            archive, approval=record, destination=tmp_path / "out"
        )


def test_materialize_approved_refuses_a_traversing_archive_member(tmp_path):
    dest, approval, archive = _approved_recording(tmp_path)
    record = tmp_path / "approval.json"
    record.write_text(json.dumps(approval), encoding="utf-8")
    hostile = tmp_path / "hostile.approved.zip"
    with zipfile.ZipFile(hostile, "w") as zf:
        zf.writestr("../escaped.json", "{}")

    with pytest.raises(SanitizationError, match="unsafe path"):
        materialize_approved_derivative(
            hostile, approval=record, destination=tmp_path / "out"
        )
    assert not (tmp_path / "escaped.json").exists()


def test_materialize_approved_refuses_an_archive_carrying_its_own_approval(tmp_path):
    dest, approval, archive = _approved_recording(tmp_path)
    record = tmp_path / "approval.json"
    record.write_text(json.dumps(approval), encoding="utf-8")
    hostile = tmp_path / "hostile.approved.zip"
    with zipfile.ZipFile(archive) as src, zipfile.ZipFile(hostile, "w") as dst:
        for info in src.infolist():
            dst.writestr(info, src.read(info.filename))
        dst.writestr(APPROVAL_NAME, json.dumps(approval))

    with pytest.raises(SanitizationError, match="own approval"):
        materialize_approved_derivative(
            hostile, approval=record, destination=tmp_path / "out"
        )


def test_materialize_approved_refuses_a_non_empty_destination(tmp_path):
    dest, approval, archive = _approved_recording(tmp_path)
    record = tmp_path / "approval.json"
    record.write_text(json.dumps(approval), encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    (out / "prior.json").write_text("{}", encoding="utf-8")

    with pytest.raises(SanitizationError, match="not empty"):
        materialize_approved_derivative(archive, approval=record, destination=out)
    assert (out / "prior.json").read_text() == "{}"


def test_materialize_approved_refuses_a_policy_envelope_without_its_signature(tmp_path):
    dest, approval, archive = _approved_recording(tmp_path)
    envelope = build_ingest_manifest(dest)
    envelope["approval"]["method"] = "policy"
    record = tmp_path / "envelope.json"
    record.write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(SanitizationError, match="policy"):
        materialize_approved_derivative(
            archive, approval=record, destination=tmp_path / "out"
        )


def test_materialize_approved_verifies_a_policy_signature_when_the_key_is_present(
    tmp_path, monkeypatch
):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    approve_derivative(dest, source=source, reviewer="policy:x", automatic=True)
    key = base64.b64encode(b"k" * 32).decode("ascii")
    monkeypatch.setenv("OPENADAPT_SANITIZATION_POLICY_KEY_ID", "policy-key-1")
    monkeypatch.setenv("OPENADAPT_SANITIZATION_POLICY_KEY", key)
    envelope = build_ingest_manifest(dest)
    record = tmp_path / "envelope.json"
    record.write_text(json.dumps(envelope), encoding="utf-8")

    materialized = materialize_approved_derivative(
        approved_archive_path(dest), approval=record, destination=tmp_path / "good"
    )
    assert materialized["automatic"] is True

    envelope["approval"]["policy_signature"] = "a" * 64
    record.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(SanitizationError, match="policy approval signature"):
        materialize_approved_derivative(
            approved_archive_path(dest), approval=record, destination=tmp_path / "bad"
        )


def test_materialize_approved_cli_round_trips(tmp_path, capsys):
    from openadapt_flow.__main__ import main

    dest, approval, archive = _approved_recording(tmp_path)
    record = tmp_path / "approval.json"
    record.write_text(json.dumps(approval), encoding="utf-8")
    out = tmp_path / "elsewhere" / "recording"

    code = main(
        [
            "materialize-approved",
            "--archive",
            str(archive),
            "--approval",
            str(record),
            "--out",
            str(out),
            "--expect-archive-sha256",
            approval["approved_derivative_sha256"],
        ]
    )

    assert code == 0
    assert "alice" in capsys.readouterr().out
    assert load_valid_approval(out)["reviewer"] == "alice"


# -- wrap programs: declared generated files -----------------------------------


class PresidioLikeScrubber:
    """The false positives the real NER scrub produced on a wrap program.

    Seen on 2026-11-14 with ``en_core_web_sm``: version tokens, step ids,
    hex digests, operator handles, dotted names and loopback addresses were
    all rewritten. Real PHI is replaced too. Placeholders are left alone, so a
    second pass is stable.
    """

    def sanitization_config(self):
        return {}

    def scrub_text(self, text: str, is_separated: bool = False) -> str:
        text = text.replace("Jane Doe", "<PERSON>").replace("MRN-123", "<MRN>")
        text = text.replace("DOM/UIA/AX", "<ORGANIZATION>")
        text = re.sub(r"\b[0-9]{1,3}(?:\.[0-9]{1,3}){3}\b", "<IP_ADDRESS>", text)
        text = re.sub(r"\bv[0-9]+\b", "<US_DRIVER_LICENSE>", text)
        text = re.sub(r"\bstep_[0-9]+\b", "<LOCATION>", text)
        text = re.sub(r"\b[0-9a-f]{16,}\b", "<PERSON>", text)
        text = re.sub(r"\b[a-z]+:[a-z][a-z-]*\b", "<PERSON>", text)
        text = re.sub(r"\b[a-z]+\.[a-z]+\b", "<URL>", text)
        return text

    def scrub_image(self, image, fill_color=None):
        return image


# What ``openadapt wrap publish`` stages for a person: the keyed HMAC of the
# name (openadapt_flow.jit.principal_ids).
_REVIEWER = "hmac:" + "1f" * 32


def _wrap_files(
    bundle: Path,
    *,
    keys: Path,
    title: str = "Notes",
    literal: str = "demo",
    reviewer: str = _REVIEWER,
    admitter: str = "ci:rehearsal",
    probe: Optional[str] = None,
    extra_admission: Optional[dict] = None,
) -> None:
    """Write the generated files ``openadapt wrap publish`` stages."""
    from openadapt_flow.compiler.compile import IDCROP_REASON_STRUCTURED
    from openadapt_flow.execute.keys import (
        fingerprint_of,
        load_or_create_private_key,
        sign_bytes,
    )
    from openadapt_flow.identity_signals import signal_hash_key
    from openadapt_flow.ir import IdentityTemplate
    from openadapt_flow.jit import lifecycle
    from openadapt_flow.verify_run import new_record_probe
    from openadapt_flow.wrap import publish

    template = bundle / "templates" / "step_002.png"
    template.parent.mkdir(parents=True)
    template.write_bytes(_png())
    identity = IdentityTemplate(
        salt="646cd87caf2a01a84eda161c4aa63a40",
        punctuation_policy="strict-lexeme-punctuation-v2",
        structured="cde5be965c7069e6",
        signal_hashes={
            signal_hash_key("structured", "exact"): "a" * 64,
            signal_hash_key(
                "captured_context",
                "normalized",
                ("unicode_nfkc", "casefold", "collapse_whitespace"),
            ): "b" * 64,
        },
    )
    workflow = Workflow(
        name="save-note",
        recording_id="c770c8bdbb6c4864a5e29eec19f4bafd",
        viewport=(8, 8),
        steps=[
            Step(
                id="step_000",
                intent="type the note",
                action=ActionKind.TYPE,
                text="{note}",
            ),
            Step(
                id="step_002",
                intent="click Save",
                action=ActionKind.CLICK,
                identifier_crop_missing_reason=IDCROP_REASON_STRUCTURED,
                anchor=Anchor(
                    template="templates/step_002.png",
                    region=(0, 0, 8, 8),
                    click_point=(4, 4),
                    identity_template=identity,
                ),
            ),
        ],
    )
    workflow.save(bundle)
    (bundle / "workflow.py").write_text(render_workflow_py(workflow), encoding="utf-8")
    sealed = Workflow.load(bundle).manifest
    assert sealed is not None
    digest = sealed.content_digest

    private = load_or_create_private_key(keys)
    body = {
        "schema": lifecycle.ADMISSION_SCHEMA,
        "admission_mode": "admitter_key",
        "state": "ADMITTED",
        "workflow_id": "wf_d6611004c69b4376aea0636278e48e74",
        "digest": digest,
        "task": {
            "key": "skill-48a0f397cb2a242d-f3a612c83abd",  # gitleaks:allow (synthetic task key)
            "task_id": "skill-48a0f397cb2a242d",
            "params": {"note": "string"},
        },
        "params": ["note"],
        "policy": "clinical-write",
        "admitted_by_principal_id": admitter,
        "admitted_at": "2026-11-14T07:57:00Z",
        "reviewed_by_principal_id": None,
        "reviewed_at": None,
        "reviewed_steps": None,
        "canary": {
            "principal_id": admitter,
            "ran_at": "2026-11-14T07:57:00Z",
            "target_origin": "https://127-0-0-1.nip.io:8443",
            "outcome": "VERIFIED",
            "model_calls": 0,
            "environment": "https://127-0-0-1.nip.io:8443",
        },
        "record_check_digest": "e" * 64,
        "readback": [
            {
                "step_id": "step_002",
                "ok": True,
                "effects": [
                    {
                        "kind": "record_written",
                        "tier": "INDEPENDENT_SYSTEM",
                        "evidence": "independent_readback",
                    }
                ],
            }
        ],
        "recorded_by": "agent:generic",
        "agent_principal_id": "agent:scripted-rehearsal",
        "dialect": "generic",
        "model_key": {
            "provider": "anthropic",
            "held_by": "customer",
            "source": "env:TEST_ONLY",
            "fingerprint": "sha256:fa77d7bdb2ae64fb",
        },
        "signing_key": fingerprint_of(private.public_key()),
        **(extra_admission or {}),
    }
    admission = {**body, "signature": sign_bytes(private, lifecycle._canonical(body))}
    (bundle / lifecycle.ADMISSION_FILE).write_text(
        json.dumps(admission, indent=2), encoding="utf-8"
    )
    (bundle / lifecycle.DRAFT_MARKER).write_text(
        json.dumps(
            {"note": "compiled from a computer-use agent run", "state": "DRAFT"}
        ),
        encoding="utf-8",
    )
    section = {
        "id": "fields-step_000",
        "title": title,
        "title_source": "ui",
        "kind": "fields",
        "steps": ["step_000"],
        "fields": ["note"],
        "params": ["note"],
    }
    (bundle / "sections.json").write_text(
        json.dumps(
            {
                "schema": "openadapt.flow.sections/v1",
                "note": "Display metadata: named groups of steps for program maps.",
                "workflow_contract_sha256": "c" * 64,
                "sections": [section],
                "compiled": [section],
                "edits": [],
                "context": {
                    "step_002": {"container": title, "kind": "legend", "header": False}
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (bundle / "templates" / "layout_fingerprint.json").write_text(
        json.dumps(
            {
                "schema": "openadapt.layout-fingerprints/v1",
                "scale_landmarks": {
                    "salt": "646cd87caf2a01a84eda161c4aa63a40",
                    "steps": {"step_002": [["35009404e49e6eb9", 52.0, 122.0, 40, 24]]},
                },
                "steps": {
                    "step_002": {
                        "char_width": 8.4,
                        "landmarks": {},
                        "lines": 7,
                        "profile_sha256": None,
                        "text_height": 19,
                        "viewport": [1280, 800],
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (bundle / "templates" / "constellations.json").write_text(
        json.dumps(
            {
                "schema": "openadapt.constellations/v1",
                "steps": {
                    "step_002": {
                        "intent": "step_002",
                        "label": "Save",
                        "median_token_height": 20.0,
                        "row_band_mode": False,
                        "row_constant_tokens": ["notes"],
                        "target_edge_density": None,
                        "target_frame_contrast": None,
                        "target_h_norm": 2.7,
                        "target_ink_density": 0.12,
                        "target_is_blank": False,
                        "target_luma_std": None,
                        "target_w_norm": 8.0,
                        "tokens": [
                            {
                                "dx_norm": -1.5,
                                "dy_norm": 0.0,
                                "is_immediate_label": True,
                                "norm_text": title.lower(),
                                "text": title,
                                "weight": 1.0,
                            }
                        ],
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    match = {"list": {"literal": literal}, "note": {"param": "note"}}
    import yaml

    checks = {
        "schema_version": "openadapt.verify/v1",
        "verifier": {
            "kind": "rest",
            "base_url": "http://127.0.0.1:8917",
            "records_path": "/api/notes",
            "records_key": "records",
            "records_complete": True,
        },
        "effects": [
            {
                "kind": "record_written",
                "match": match,
                "composite_key": match,
                "count_new_only": True,
                "probe": probe
                if probe is not None
                else new_record_probe(match, reviewer),
            }
        ],
    }
    readback = bundle / publish.READBACK_PATH
    readback.parent.mkdir(parents=True)
    readback.write_text(
        f"# Confirmed by {reviewer} at 2026-11-14T07:56:48Z from verify.proposed.yaml.\n"
        + yaml.safe_dump(checks, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    (bundle / publish.MANIFEST_NAME).write_text(
        json.dumps(
            {
                "schema": publish.PUBLISH_SCHEMA,
                "parameters": ["note"],
                "input_schema": {
                    "type": "object",
                    "properties": {"note": {"type": "string"}},
                    "required": ["note"],
                    "additionalProperties": False,
                },
                "workflow_digest": digest,
                "record_check_sha256": "e" * 64,
                "saves": 1,
                "readback": {
                    "path": publish.READBACK_PATH,
                    "sha256": hashlib.sha256(readback.read_bytes()).hexdigest(),
                },
                "run_authorization": {
                    "schema_version": "openadapt.admitted-program-run-shape/v1",
                    "admission_sha256": "f" * 64,
                    "admitted_policy_name": "clinical-write",
                    "bundle_content_digest": digest,
                    "execution_profile": "standard",
                    "minimum_effect_tier": 3,
                    "qualified_effect_requirements": [],
                    "required_identity_step_ids": ["step_000", "step_002"],
                },
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )


def _tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and path.name != MANIFEST_NAME
    }


def _admission_verifies(bundle: Path, keys: Path) -> bool:
    from openadapt_flow.execute.keys import load_or_create_private_key, verify_signature
    from openadapt_flow.jit import lifecycle

    admission = json.loads((bundle / lifecycle.ADMISSION_FILE).read_text())
    body = {k: v for k, v in admission.items() if k != "signature"}
    public = load_or_create_private_key(keys).public_key()
    return verify_signature(
        public, lifecycle._canonical(body), admission["signature"]
    ) and body["digest"] == lifecycle._digest(Workflow.load(bundle))


def test_wrap_program_structure_survives_scrubbing_byte_for_byte(tmp_path):
    """Schema ids, step ids, digests, signatures and handles are not PHI."""
    from openadapt_flow.wrap import publish

    privacy.set_text_scrubber(PresidioLikeScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    source = _tree(bundle)

    destination = tmp_path / "sanitized"
    manifest = sanitize_artifact(bundle, destination, kind="bundle")

    assert manifest["execution_semantics"] == "preserved"
    assert _tree(destination) == source
    # The signed admission and the bundle's own integrity manifest still verify.
    assert _admission_verifies(destination, keys)
    Workflow.load(destination)
    published = json.loads((destination / publish.MANIFEST_NAME).read_text())
    readback = (destination / publish.READBACK_PATH).read_bytes()
    assert published["readback"]["sha256"] == hashlib.sha256(readback).hexdigest()
    assert (
        published["workflow_digest"]
        == Workflow.load(destination).manifest.content_digest
    )
    # The approval rescan reads the same declarations and agrees.
    approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")


def test_wrap_program_content_fields_are_still_scrubbed(tmp_path):
    privacy.set_text_scrubber(PresidioLikeScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys, title="Jane Doe", literal="MRN-123")

    destination = tmp_path / "sanitized"
    manifest = sanitize_artifact(bundle, destination, kind="bundle")

    assert manifest["execution_semantics"] == "not-preserved"
    for rel, data in _tree(destination).items():
        if rel.endswith((".json", ".yaml", ".py")):
            assert b"Jane Doe" not in data, rel
            assert b"MRN-123" not in data, rel
    sections = json.loads((destination / "sections.json").read_text())
    assert sections["sections"][0]["title"] == "<PERSON>"
    assert sections["context"]["step_002"]["container"] == "<PERSON>"
    constellations = json.loads(
        (destination / "templates" / "constellations.json").read_text()
    )
    token = constellations["steps"]["step_002"]["tokens"][0]
    assert token["text"] == "<PERSON>"
    assert constellations["schema"] == "openadapt.constellations/v1"
    assert token["dx_norm"] == -1.5
    # Structure around the scrubbed content is untouched.
    assert sections["schema"] == "openadapt.flow.sections/v1"
    assert sections["sections"][0]["steps"] == ["step_000"]
    import yaml

    checks = yaml.safe_load((destination / "readback" / "verify.yaml").read_text())
    effect = checks["effects"][0]
    assert effect["match"]["list"] == {"literal": "<MRN>"}
    # The probe spelled out the literal, so it is no longer the rendering of a
    # scrub-stable match and is scrubbed with it.
    assert "MRN-123" not in effect["probe"]
    assert checks["schema_version"] == "openadapt.verify/v1"
    assert checks["verifier"]["base_url"] == "http://127.0.0.1:8917"
    approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")


@pytest.mark.parametrize(
    "case",
    ["free_text_principal", "undeclared_field", "hand_written_probe", "free_comment"],
)
def test_free_text_in_a_wrap_structural_or_unknown_field_is_scrubbed(tmp_path, case):
    """A structural field keeps only machine-shaped values; unknown fields scrub."""
    privacy.set_text_scrubber(PresidioLikeScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    options: dict = {}
    if case == "free_text_principal":
        options["admitter"] = "Jane Doe"
    elif case == "undeclared_field":
        options["extra_admission"] = {"operator_note": "called Jane Doe"}
    elif case == "hand_written_probe":
        options["probe"] = "new note for Jane Doe (confirmed by rehearsal.reviewer)"
    else:
        options["reviewer"] = "Jane Doe"
    _wrap_files(bundle, keys=keys, **options)

    destination = tmp_path / "sanitized"
    manifest = sanitize_artifact(bundle, destination, kind="bundle")

    assert manifest["execution_semantics"] == "not-preserved"
    for rel, data in _tree(destination).items():
        if rel.endswith((".json", ".yaml", ".py")):
            assert b"Jane Doe" not in data, rel


@pytest.mark.parametrize(
    "value", ["jane.doe", "user:jane.doe", "4165550123", "MRN-0012345"]
)
def test_a_principal_that_is_not_a_machine_handle_never_leaves(tmp_path, value):
    """Names and record numbers pass a scrubber; the principal shape stops them."""
    privacy.set_text_scrubber(PresidioLikeScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys, admitter=value, reviewer=value)

    destination = tmp_path / "sanitized"
    manifest = sanitize_artifact(bundle, destination, kind="bundle")

    assert manifest["execution_semantics"] == "not-preserved"
    for rel, data in _tree(destination).items():
        if rel.endswith((".json", ".yaml", ".py")):
            assert value.encode() not in data, rel
    from openadapt_flow.jit import lifecycle

    admission = json.loads((destination / lifecycle.ADMISSION_FILE).read_text())
    assert admission["admitted_by_principal_id"] == "<PRINCIPAL>"
    assert admission["canary"]["principal_id"] == "<PRINCIPAL>"


@pytest.mark.parametrize(
    "value",
    [
        "ci:rehearsal",
        "agent:scripted-rehearsal",
        "service:intake",
        "sha256:fa77d7bdb2ae64fb",
        "hmac:" + "ab" * 32,
    ],
)
def test_machine_handles_and_hmacs_stay_plaintext(tmp_path, value):
    privacy.set_text_scrubber(PresidioLikeScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys, admitter=value, reviewer=value)

    manifest = sanitize_artifact(bundle, tmp_path / "sanitized", kind="bundle")

    assert manifest["execution_semantics"] == "preserved"
    assert _admission_verifies(tmp_path / "sanitized", keys)


def test_the_principal_shape_matches_the_publish_allowlist():
    from openadapt_flow.jit.principal_ids import DISCLOSABLE_PRINCIPAL
    from openadapt_flow.sanitized_artifact import _SHAPES

    for value in (
        "ci:rehearsal",
        "agent:x",
        "service:a.b-c_d",
        "ed25519:" + "0" * 64,
        "standard-change:" + "a" * 64,
        "self-repair:probe",
        "hmac:" + "f" * 64,
        "jane.doe",
        "user:jane.doe",
        "CI:Release",
        "4165550123",
        "MRN-0012345",
        "hmac:abc",
    ):
        assert bool(_SHAPES["principal"].fullmatch(value)) == bool(
            DISCLOSABLE_PRINCIPAL.fullmatch(value)
        ), value


def test_a_wrap_file_with_another_schema_falls_back_to_general_scrubbing(tmp_path):
    privacy.set_text_scrubber(PresidioLikeScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    sections = json.loads((bundle / "sections.json").read_text())
    sections["schema"] = "openadapt.flow.sections/v9"
    (bundle / "sections.json").write_text(json.dumps(sections), encoding="utf-8")

    manifest = sanitize_artifact(bundle, tmp_path / "sanitized", kind="bundle")

    assert manifest["execution_semantics"] == "not-preserved"


def test_declared_wrap_file_names_and_schemas_match_their_owners():
    from openadapt_flow.jit import lifecycle
    from openadapt_flow.runtime.constellation_grounder import (
        CONSTELLATION_ASSET,
        CONSTELLATION_SCHEMA,
    )
    from openadapt_flow.runtime.layout_drift import (
        FINGERPRINT_ASSET,
        FINGERPRINT_SCHEMA,
    )
    from openadapt_flow.sanitized_artifact import _declared_bundle_files
    from openadapt_flow.sections import ProgramSections
    from openadapt_flow.verify_run import VERIFY_CONFIG_SCHEMA
    from openadapt_flow.wrap import publish

    declared = _declared_bundle_files()
    expected = {
        lifecycle.ADMISSION_FILE: lifecycle.ADMISSION_SCHEMA,
        publish.MANIFEST_NAME: publish.PUBLISH_SCHEMA,
        publish.READBACK_PATH: VERIFY_CONFIG_SCHEMA,
        "sections.json": ProgramSections.model_fields["schema_"].default,
        FINGERPRINT_ASSET: FINGERPRINT_SCHEMA,
        CONSTELLATION_ASSET: CONSTELLATION_SCHEMA,
        lifecycle.DRAFT_MARKER: None,
    }
    assert set(declared) == set(expected)
    for rel, schema in expected.items():
        rule = declared[rel].schema
        assert (rule[1] if rule else None) == (
            frozenset({schema}) if schema else None
        ), rel


class AuthSyntaxScrubber(FakeScrubber):
    """Model NER false positives on auth references, while catching literals."""

    def sanitization_config(self):
        return {}

    def scrub_text(self, text: str, is_separated: bool = False) -> str:
        for value in (
            "X-Api-Key",
            "NOTES_READER_KEY",
            "ACCESS_TOKEN",
            "BASIC_CREDENTIALS",
            "sk_live_SYNTHETIC_CREDENTIAL",
        ):
            text = text.replace(value, "<SECRET>")
        return super().scrub_text(text, is_separated)


@pytest.mark.parametrize(
    "auth",
    [
        {"header": "X-Api-Key", "value_env": "NOTES_READER_KEY"},
        {"bearer_env": "ACCESS_TOKEN"},
        {"basic_env": "BASIC_CREDENTIALS"},
    ],
)
def test_readback_auth_references_survive_without_resolving_credentials(tmp_path, auth):
    import yaml

    from openadapt_flow.runtime.effects.auth import AuthRef

    privacy.set_text_scrubber(AuthSyntaxScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    readback = bundle / "readback/verify.yaml"
    checks = yaml.safe_load(readback.read_text())
    checks["verifier"]["auth"] = auth
    readback.write_text(yaml.safe_dump(checks, sort_keys=False))
    before = readback.read_bytes()

    manifest = sanitize_artifact(bundle, tmp_path / "sanitized", kind="bundle")

    assert manifest["execution_semantics"] == "preserved"
    assert (tmp_path / "sanitized/readback/verify.yaml").read_bytes() == before
    assert _admission_verifies(tmp_path / "sanitized", keys)
    # The same wiring still resolves on the customer machine. The credential
    # is deliberately not in the bundle or sanitized derivative.
    reference = AuthRef.model_validate(auth)
    resolved = reference.resolve_headers(
        {
            value: "local-only-secret"
            for key, value in auth.items()
            if key.endswith("_env")
        }
    )
    assert set(resolved) == {auth.get("header", "Authorization")}
    assert all(
        b"local-only-secret" not in raw
        for raw in _tree(tmp_path / "sanitized").values()
    )


@pytest.mark.parametrize(
    "auth",
    [
        {"header": "Jane Doe", "value_env": "NOTES_READER_KEY"},
        {"header": "X-Api-Key", "value_env": "Jane Doe"},
        {"bearer_env": "Bearer sk_live_SYNTHETIC_CREDENTIAL"},
        {"basic_env": "Jane Doe:sk_live_SYNTHETIC_CREDENTIAL"},
        {
            "header": "X-Api-Key",
            "value_env": "NOTES_READER_KEY",
            "value": "sk_live_SYNTHETIC_CREDENTIAL",
        },
    ],
)
def test_readback_auth_free_text_and_credential_literals_are_still_scrubbed(
    tmp_path, auth
):
    import yaml

    privacy.set_text_scrubber(AuthSyntaxScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    readback = bundle / "readback/verify.yaml"
    checks = yaml.safe_load(readback.read_text())
    checks["verifier"]["auth"] = auth
    readback.write_text(yaml.safe_dump(checks, sort_keys=False))

    manifest = sanitize_artifact(bundle, tmp_path / "sanitized", kind="bundle")

    assert manifest["execution_semantics"] == "not-preserved"
    derivative = (tmp_path / "sanitized/readback/verify.yaml").read_text()
    assert "Jane Doe" not in derivative
    assert "sk_live_SYNTHETIC_CREDENTIAL" not in derivative


def test_readback_auth_declaration_covers_the_runtime_reference_schema():
    from openadapt_flow.runtime.effects.auth import AuthRef
    from openadapt_flow.sanitized_artifact import _declared_bundle_files

    declared = _declared_bundle_files()["readback/verify.yaml"]
    fields = {
        path[-1] for path, _shape in declared.fields if path[:2] == ("verifier", "auth")
    }
    assert fields == set(AuthRef.model_fields)


def test_auth_reference_shapes_are_not_global_scrubber_exemptions(tmp_path):
    import yaml

    privacy.set_text_scrubber(AuthSyntaxScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    readback = bundle / "readback/verify.yaml"
    checks = yaml.safe_load(readback.read_text())
    checks["extra"] = {"header": "X-Api-Key", "value_env": "NOTES_READER_KEY"}
    readback.write_text(yaml.safe_dump(checks, sort_keys=False))

    manifest = sanitize_artifact(bundle, tmp_path / "sanitized", kind="bundle")

    assert manifest["execution_semantics"] == "not-preserved"
    extra = yaml.safe_load((tmp_path / "sanitized/readback/verify.yaml").read_text())[
        "extra"
    ]
    assert extra == {"header": "<SECRET>", "value_env": "<SECRET>"}


@pytest.mark.parametrize("field", ["header", "value_env", "bearer_env", "basic_env"])
@pytest.mark.parametrize(
    "literal",
    [
        "sk_live_SYNTHETIC_CREDENTIAL",
        "ghp_0123456789abcdefghijklmnopqrstuvwxyzABCD",
        "AKIAIOSFODNN7EXAMPLE",
        "rk_test_SYNTHETIC_CREDENTIAL",
        "xoxb-SYNTHETIC-CREDENTIAL",
        "glpat-SYNTHETIC-CREDENTIAL",
        "A7K9M2P4R6T8V0X3Z5B1D9F2H4J6L8N0",
        "aB3dE5gH7jK9mN2pQ4sT6vW8yZ0cF1iL",
        "eyJhbGciOiJub25lIn0.eyJzdWIiOiJzeW50aGV0aWMifQ.synthetic",
    ],
)
def test_readback_auth_refuses_shape_valid_credentials_without_phi_detection(
    tmp_path, field, literal
):
    import yaml

    # This scrubber does NOT detect credentials. Refusal must be deterministic,
    # rather than depending on a PHI provider's token recognizers.
    privacy.set_text_scrubber(FakeScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    readback = bundle / "readback/verify.yaml"
    checks = yaml.safe_load(readback.read_text())
    checks["verifier"]["auth"] = (
        {"header": "X-Api-Key", "value_env": "NOTES_READER_KEY", field: literal}
        if field in {"header", "value_env"}
        else {field: literal}
    )
    readback.write_text(yaml.safe_dump(checks, sort_keys=False))

    manifest = sanitize_artifact(bundle, tmp_path / "sanitized", kind="bundle")

    assert manifest["execution_semantics"] == "not-preserved"
    assert all(
        literal.encode() not in raw for raw in _tree(tmp_path / "sanitized").values()
    )
    auth = yaml.safe_load((tmp_path / "sanitized/readback/verify.yaml").read_text())[
        "verifier"
    ]["auth"]
    assert auth == "<redacted>"


@pytest.mark.parametrize("shape", ["env_name", "http_header"])
def test_auth_reference_identifier_length_is_bounded(shape):
    from openadapt_flow.sanitized_artifact import _SHAPES

    assert _SHAPES[shape].fullmatch("A_" * 32)
    assert not _SHAPES[shape].fullmatch("A_" * 32 + "A")


def _scrub_auth_document(auth, scrubber):
    import yaml

    from openadapt_flow.sanitized_artifact import _scrub_structured_text
    from openadapt_flow.verify_run import VERIFY_CONFIG_SCHEMA

    original = yaml.safe_dump(
        {
            "schema_version": VERIFY_CONFIG_SCHEMA,
            "verifier": {"kind": "rest", "auth": auth},
        },
        sort_keys=False,
    )
    result = _scrub_structured_text(
        original,
        suffix=".yaml",
        scrubber=scrubber,
        redactions=[],
        rel="readback/verify.yaml",
        kind="bundle",
        path_map={},
        known_paths={"readback/verify.yaml"},
    )
    assert result is not None
    return original, result[0]


def _reference_with(field, value):
    return (
        {"header": "X-Api-Key", "value_env": "NOTES_READER_KEY", field: value}
        if field in {"header", "value_env"}
        else {field: value}
    )


@pytest.mark.parametrize("field", ["header", "value_env", "bearer_env", "basic_env"])
@settings(max_examples=40, deadline=None)
@given(suffix=st.text(alphabet="0123456789ABCDEF", min_size=19, max_size=63))
def test_auth_reference_rejects_opaque_hex_independently_of_entropy(field, suffix):
    import yaml

    from openadapt_flow.report_redaction import REDACTED

    literal = "A" + suffix
    original, output = _scrub_auth_document(
        _reference_with(field, literal), FakeScrubber()
    )
    assert output != original
    assert literal not in output
    assert yaml.safe_load(output)["verifier"]["auth"] == REDACTED


@pytest.mark.parametrize("field", ["header", "value_env", "bearer_env", "basic_env"])
@settings(max_examples=40, deadline=None)
@given(
    words=st.lists(
        st.text(alphabet="ABCDEF0123456789", min_size=5, max_size=8),
        min_size=4,
        max_size=6,
    ),
    separator=st.sampled_from(["_", "-"]),
)
def test_auth_reference_separators_do_not_exempt_opaque_hex(field, words, separator):
    import yaml

    from openadapt_flow.report_redaction import REDACTED

    literal = "A" + separator.join(words)
    original, output = _scrub_auth_document(
        _reference_with(field, literal), FakeScrubber()
    )
    assert output != original
    assert literal not in output
    assert yaml.safe_load(output)["verifier"]["auth"] == REDACTED


@pytest.mark.parametrize("field", ["header", "value_env", "bearer_env", "basic_env"])
@settings(max_examples=40, deadline=None)
@given(
    words=st.lists(
        st.text(alphabet="GHIJ", min_size=5, max_size=8),
        min_size=4,
        max_size=6,
    ),
    separator=st.sampled_from(["_", "-"]),
)
def test_auth_reference_separators_do_not_exempt_nonhex_opaque_values(
    field, words, separator
):
    import yaml

    from openadapt_flow.report_redaction import REDACTED

    literal = "G" + separator.join(words)
    original, output = _scrub_auth_document(
        _reference_with(field, literal), FakeScrubber()
    )
    assert output != original
    assert literal not in output
    assert yaml.safe_load(output)["verifier"]["auth"] == REDACTED


@pytest.mark.parametrize("field", ["header", "value_env", "bearer_env", "basic_env"])
def test_auth_reference_public_name_limit_applies_across_word_boundaries(field):
    import yaml

    from openadapt_flow.report_redaction import REDACTED

    # Both are plausible local names. Only the shorter spelling belongs to
    # the conservative outbound profile; neither entropy nor a separator
    # gives the longer spelling a preservation exemption.
    allowed = "LONGNAME_SHORT_PUBLIC"
    refused = "LONGNAME_PUBLIC_NAMING"
    original, output = _scrub_auth_document(
        _reference_with(field, allowed), IdentifierHostileScrubber()
    )
    assert output == original
    original, output = _scrub_auth_document(
        _reference_with(field, refused), IdentifierHostileScrubber()
    )
    assert output != original
    assert refused not in output
    assert yaml.safe_load(output)["verifier"]["auth"] == REDACTED


@pytest.mark.parametrize("field", ["header", "value_env", "bearer_env", "basic_env"])
@pytest.mark.parametrize("word", ["G" * 20, "GHIJ" * 6])
def test_auth_reference_long_words_are_opaque_without_an_entropy_exception(field, word):
    import yaml

    from openadapt_flow.report_redaction import REDACTED

    literal = "LOCAL_" + word
    original, output = _scrub_auth_document(
        _reference_with(field, literal), FakeScrubber()
    )
    assert output != original
    assert literal not in output
    assert yaml.safe_load(output)["verifier"]["auth"] == REDACTED


def test_auth_reference_short_mixed_separator_value_is_not_a_header_exemption():
    import yaml

    from openadapt_flow.report_redaction import REDACTED

    literal = "word_fragment-part"
    original, output = _scrub_auth_document(
        _reference_with("header", literal), FakeScrubber()
    )
    assert output != original
    assert literal not in output
    assert yaml.safe_load(output)["verifier"]["auth"] == REDACTED


@pytest.mark.parametrize(
    ("field", "name"),
    [
        ("header", "Authorization"),
        ("header", "X-Api-Key"),
        ("header", "x-request-id"),
        ("header", "X-API-Key"),
        ("header", "SERVICE2_READER_KEY"),
        ("value_env", "SERVICE2_READER_KEY"),
        ("bearer_env", "SERVICE2_ACCESS_TOKEN"),
        ("basic_env", "SERVICE2_CREDENTIALS"),
    ],
)
def test_auth_reference_public_name_profile_preserves_wiring(field, name):
    original, output = _scrub_auth_document(
        _reference_with(field, name), IdentifierHostileScrubber()
    )
    assert output == original


@settings(max_examples=40, deadline=None)
@given(
    prefix=st.sampled_from(["sk-proj-", "sk-ant-", "rk-", "xoxe-", "xapp-", "XOXZ-"]),
    groups=st.lists(
        st.text(alphabet="aAbBcCdD0123456789", min_size=1, max_size=4),
        min_size=4,
        max_size=8,
    ),
)
def test_auth_reference_rejects_short_segmented_secret_families(prefix, groups):
    import yaml

    from openadapt_flow.report_redaction import REDACTED

    literal = prefix + "-".join(groups)
    assert len(literal) <= 64
    original, output = _scrub_auth_document(
        _reference_with("header", literal), FakeScrubber()
    )
    assert output != original and literal not in output
    assert yaml.safe_load(output)["verifier"]["auth"] == REDACTED


_AUTH_NESTED_LITERALS = st.recursive(
    st.just("sk_live_SYNTHETIC_CREDENTIAL"),
    lambda child: st.one_of(
        st.lists(child, min_size=1, max_size=3),
        st.dictionaries(
            st.sampled_from(["token", "value", "nested"]), child, min_size=1, max_size=3
        ),
    ),
    max_leaves=5,
)


@settings(max_examples=40, deadline=None)
@given(
    unknown=st.sampled_from(["token", "value", "bearer", "nested", "reference"]),
    child=_AUTH_NESTED_LITERALS,
)
def test_auth_reference_record_is_closed_even_when_provider_misses_nested_values(
    unknown, child
):
    import yaml

    from openadapt_flow.report_redaction import REDACTED

    original, output = _scrub_auth_document(
        {"header": "X-Api-Key", "value_env": "NOTES_READER_KEY", unknown: child},
        FakeScrubber(),
    )
    assert output != original
    assert "sk_live_SYNTHETIC_CREDENTIAL" not in output
    assert yaml.safe_load(output)["verifier"]["auth"] == REDACTED


class IdentifierHostileScrubber(FakeScrubber):
    def scrub_text(self, text, is_separated=False):
        return "<ORGANIZATION>"


@pytest.mark.parametrize("field", ["header", "value_env", "bearer_env", "basic_env"])
@settings(max_examples=30, deadline=None)
@given(
    words=st.lists(
        st.sampled_from(["NOTES", "READER", "SERVICE", "REPORT", "LOCAL", "ACCESS"]),
        min_size=1,
        max_size=6,
    )
)
def test_auth_reference_valid_names_survive_provider_false_positives(field, words):
    import yaml

    from openadapt_flow.report_redaction import REDACTED

    name = "_".join(words) + "_KEY"
    original, output = _scrub_auth_document(
        _reference_with(field, name), IdentifierHostileScrubber()
    )
    if len("".join(words) + "KEY") < 20:
        assert output == original
    else:
        # Valid local AuthRef names may exceed the narrower outbound profile.
        assert output != original
        assert name not in output
        assert yaml.safe_load(output)["verifier"]["auth"] == REDACTED


@pytest.mark.parametrize("field", ["header", "value_env", "bearer_env", "basic_env"])
@pytest.mark.parametrize(
    "literal",
    [
        ("ABCDEF0123456789" * 2)[:-1] + "0",
        "ABCD1234_EFAB5678_CDEF9012",
        "LOCAL_" + "GHIJ" * 6,
    ],
)
def test_readback_auth_opaque_hex_makes_whole_bundle_unpublishable(
    tmp_path, field, literal
):
    import yaml

    privacy.set_text_scrubber(FakeScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    readback = bundle / "readback/verify.yaml"
    document = yaml.safe_load(readback.read_text())
    document["verifier"]["auth"] = _reference_with(field, literal)
    readback.write_text(yaml.safe_dump(document, sort_keys=False))

    manifest = sanitize_artifact(bundle, tmp_path / "sanitized", kind="bundle")

    assert manifest["execution_semantics"] == "not-preserved"
    assert all(
        literal.encode() not in raw for raw in _tree(tmp_path / "sanitized").values()
    )


@pytest.mark.parametrize(
    "case",
    [
        "unknown_leaf",
        "unknown_nested",
        "known_container",
        "secret_key",
        "scalar",
        "sequence",
    ],
)
def test_readback_auth_invalid_record_makes_whole_bundle_unpublishable(tmp_path, case):
    import yaml

    from openadapt_flow.report_redaction import REDACTED

    literal = "sk_live_SYNTHETIC_CREDENTIAL"
    valid = {"header": "X-Api-Key", "value_env": "NOTES_READER_KEY"}
    auth = {
        "unknown_leaf": {**valid, "value": literal},
        "unknown_nested": {**valid, "nested": {"token": literal}},
        "known_container": {**valid, "value_env": {"token": literal}},
        "secret_key": {**valid, literal: "ignored"},
        "scalar": literal,
        "sequence": [literal],
    }[case]
    privacy.set_text_scrubber(FakeScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    readback = bundle / "readback/verify.yaml"
    document = yaml.safe_load(readback.read_text())
    document["verifier"]["auth"] = auth
    readback.write_text(yaml.safe_dump(document, sort_keys=False))

    manifest = sanitize_artifact(bundle, tmp_path / "sanitized", kind="bundle")

    assert manifest["execution_semantics"] == "not-preserved"
    assert all(
        literal.encode() not in raw for raw in _tree(tmp_path / "sanitized").values()
    )
    assert (
        yaml.safe_load((tmp_path / "sanitized/readback/verify.yaml").read_text())[
            "verifier"
        ]["auth"]
        == REDACTED
    )


@pytest.mark.parametrize("encoding", ["yaml", "json"])
def test_auth_reference_document_rejects_discarded_duplicate_values(encoding):
    from openadapt_flow.sanitized_artifact import _scrub_structured_text
    from openadapt_flow.verify_run import VERIFY_CONFIG_SCHEMA

    if encoding == "yaml":
        raw = (
            f"schema_version: {VERIFY_CONFIG_SCHEMA}\nverifier:\n  kind: rest\n  auth:\n"
            "    header: sk_live_SYNTHETIC_CREDENTIAL\n"
            "    header: X-Api-Key\n    value_env: NOTES_READER_KEY\n"
        )
    else:
        raw = (
            '{"schema_version":'
            + json.dumps(VERIFY_CONFIG_SCHEMA)
            + ',"verifier":{"kind":"rest","auth":{'
            '"header":"sk_live_SYNTHETIC_CREDENTIAL",'
            '"header":"X-Api-Key","value_env":"NOTES_READER_KEY"}}}'
        )
    with pytest.raises(SanitizationError, match="Reference document repeats a field"):
        _scrub_structured_text(
            raw,
            suffix=".yaml",
            scrubber=FakeScrubber(),
            redactions=[],
            rel="readback/verify.yaml",
            kind="bundle",
            path_map={},
            known_paths=set(),
        )


def test_auth_reference_document_rejects_merged_overrides_without_provider_detection():
    from openadapt_flow.sanitized_artifact import _scrub_structured_text
    from openadapt_flow.verify_run import VERIFY_CONFIG_SCHEMA

    raw = (
        f"schema_version: {VERIFY_CONFIG_SCHEMA}\n"
        "defaults: &defaults\n  header: sk_live_SYNTHETIC_CREDENTIAL\n"
        "  value_env: NOTES_READER_KEY\nverifier:\n  kind: rest\n"
        "  auth:\n    <<: *defaults\n    header: X-Api-Key\n"
    )
    with pytest.raises(SanitizationError, match="Reference document repeats a field"):
        _scrub_structured_text(
            raw,
            suffix=".yaml",
            scrubber=FakeScrubber(),
            redactions=[],
            rel="readback/verify.yaml",
            kind="bundle",
            path_map={},
            known_paths=set(),
        )


def test_auth_reference_document_keeps_unambiguous_alias_bytes():
    from openadapt_flow.sanitized_artifact import _scrub_structured_text
    from openadapt_flow.verify_run import VERIFY_CONFIG_SCHEMA

    raw = (
        f"schema_version: {VERIFY_CONFIG_SCHEMA}\n"
        "defaults: &defaults\n  header: X-Api-Key\n  value_env: NOTES_READER_KEY\n"
        "verifier:\n  kind: rest\n  auth: *defaults\n"
    )
    result = _scrub_structured_text(
        raw,
        suffix=".yaml",
        scrubber=FakeScrubber(),
        redactions=[],
        rel="readback/verify.yaml",
        kind="bundle",
        path_map={},
        known_paths=set(),
    )
    assert result is not None and result[0] == raw


class FieldNameNerScrubber(PresidioLikeScrubber):
    """Real NER tags generated field names as entities (``dx_norm`` as an
    organization); a declared file must not let that change it."""

    def scrub_text(self, text: str, is_separated: bool = False) -> str:
        for name in ("dx_norm", "dy_norm", "median_token_height", "target_w_norm"):
            text = text.replace(name, "<ORGANIZATION>")
        return super().scrub_text(text, is_separated)


def test_constellation_field_names_survive_ner_false_positives(tmp_path):
    from openadapt_flow.runtime.constellation_grounder import (
        ConstellationToken,
        TargetConstellation,
    )

    privacy.set_text_scrubber(FieldNameNerScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    source = _tree(bundle)
    # Every field the writer's models carry is in the fixture, so a field
    # added to them later shows up here.
    written = json.loads(source["templates/constellations.json"])["steps"]["step_002"]
    assert set(written) == set(TargetConstellation.model_fields)
    assert set(written["tokens"][0]) == set(ConstellationToken.model_fields)

    manifest = sanitize_artifact(bundle, tmp_path / "sanitized", kind="bundle")

    assert manifest["execution_semantics"] == "preserved"
    assert _tree(tmp_path / "sanitized") == source


def _declared_shapes(rel: str) -> dict[tuple[str, ...], str]:
    from openadapt_flow.sanitized_artifact import _declared_bundle_files

    return dict(_declared_bundle_files()[rel].fields)


def _scalar_type(annotation: Any) -> Any:
    """``Optional[float]`` -> ``float``; anything else unchanged."""
    args = [a for a in typing.get_args(annotation) if a is not type(None)]
    if (
        typing.get_origin(annotation) in (typing.Union, types.UnionType)
        and len(args) == 1
    ):
        return args[0]
    return annotation


def test_every_constellation_model_field_is_declared_with_its_shape():
    from openadapt_flow.runtime.constellation_grounder import (
        ConstellationToken,
        TargetConstellation,
    )

    shapes = _declared_shapes("templates/constellations.json")
    for model, prefix in (
        (TargetConstellation, ("steps", "*")),
        (ConstellationToken, ("steps", "*", "tokens", "*")),
    ):
        for name, info in model.model_fields.items():
            kind = _scalar_type(info.annotation)
            if model is TargetConstellation and name == "tokens":
                continue  # declared field by field through ConstellationToken
            if typing.get_origin(kind) is list:
                assert (*prefix, name, "*") in shapes, name
                assert shapes[(*prefix, name, "*")] != "number", name
                continue
            assert (*prefix, name) in shapes, f"{model.__name__}.{name} is undeclared"
            if kind in (float, int, bool):
                assert shapes[(*prefix, name)] == "number", name
            else:
                assert shapes[(*prefix, name)] != "number", name


def test_every_layout_fingerprint_number_is_declared_as_a_number():
    import dataclasses

    from openadapt_flow.runtime.layout_drift import LayoutFingerprint

    shapes = _declared_shapes("templates/layout_fingerprint.json")
    hints = typing.get_type_hints(LayoutFingerprint)
    for field in dataclasses.fields(LayoutFingerprint):
        kind = _scalar_type(hints[field.name])
        if kind in (float, int, bool):
            assert shapes[("steps", "*", field.name)] == "number", field.name
    assert shapes[("steps", "*", "viewport", "*")] == "number"


@pytest.mark.parametrize(
    "viewport",
    [
        "OPAQUE_CLINIC_TOKEN",
        {"OPAQUE_CLINIC_TOKEN": 1},
        ["OPAQUE_CLINIC_TOKEN"],
        [1280, 800, "OPAQUE_CLINIC_TOKEN"],
        [True, 800],
        None,
    ],
)
def test_a_viewport_that_is_not_two_numbers_is_replaced_whole(tmp_path, viewport):
    """Only the viewport's elements were declared numbers, so a viewport that
    was itself a string went to the scrubber, which keeps an identifier it
    does not recognize."""
    from openadapt_flow.report_redaction import REDACTED

    privacy.set_text_scrubber(PresidioLikeScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    layout_path = bundle / "templates" / "layout_fingerprint.json"
    layout = json.loads(layout_path.read_text())
    layout["steps"]["step_002"]["viewport"] = viewport
    layout_path.write_text(json.dumps(layout), encoding="utf-8")

    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")

    for rel, data in _tree(destination).items():
        assert b"OPAQUE_CLINIC_TOKEN" not in data, rel
    out_layout = json.loads(
        (destination / "templates" / "layout_fingerprint.json").read_text()
    )
    assert out_layout["steps"]["step_002"]["viewport"] == REDACTED
    assert out_layout["steps"]["step_002"]["char_width"] == 8.4


def test_a_two_number_viewport_is_kept():
    from openadapt_flow.sanitized_artifact import _is_number_pair

    assert _is_number_pair([1280, 800])
    assert _is_number_pair([1280.5, 0])
    assert not _is_number_pair([1280])
    assert not _is_number_pair([1280, True])
    assert not _is_number_pair((1280, 800))
    assert not _is_number_pair("1280x800")


def test_a_string_in_a_number_field_is_replaced_even_if_unrecognized(tmp_path):
    from openadapt_flow.report_redaction import REDACTED

    # The scrubber recognizes neither value: only the declared shape stops them.
    privacy.set_text_scrubber(PresidioLikeScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    path = bundle / "templates" / "constellations.json"
    constellations = json.loads(path.read_text())
    step = constellations["steps"]["step_002"]
    step["tokens"][0]["dx_norm"] = "Alvarez"
    step["target_is_blank"] = "MRN 4471"
    # Nothing under a list or object has a shape of its own.
    step["tokens"][0]["weight"] = ["Alvarez"]
    step["target_w_norm"] = {"Alvarez": "MRN 4471"}
    path.write_text(json.dumps(constellations), encoding="utf-8")
    layout_path = bundle / "templates" / "layout_fingerprint.json"
    layout = json.loads(layout_path.read_text())
    layout["steps"]["step_002"]["lines"] = "Alvarez"
    layout["steps"]["step_002"]["viewport"] = [1280, "MRN 4471"]
    layout_path.write_text(json.dumps(layout), encoding="utf-8")

    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")

    for rel, data in _tree(destination).items():
        assert b"Alvarez" not in data, rel
        assert b"MRN 4471" not in data, rel
    out = json.loads((destination / "templates" / "constellations.json").read_text())
    step = out["steps"]["step_002"]
    assert step["tokens"][0]["dx_norm"] == REDACTED
    assert step["target_is_blank"] == REDACTED
    assert step["tokens"][0]["weight"] == REDACTED
    assert step["target_w_norm"] == REDACTED
    # Numbers and booleans beside them are kept as they were.
    assert step["tokens"][0]["dy_norm"] == 0.0
    assert step["row_band_mode"] is False
    assert step["target_edge_density"] is None
    out_layout = json.loads(
        (destination / "templates" / "layout_fingerprint.json").read_text()
    )
    assert out_layout["steps"]["step_002"]["lines"] == REDACTED
    # A malformed viewport is replaced as a whole.
    assert out_layout["steps"]["step_002"]["viewport"] == REDACTED
    assert out_layout["steps"]["step_002"]["char_width"] == 8.4


# --- R2: approval archives only verified bytes; strict JSON everywhere ---


def test_a_nested_sanitization_manifest_name_is_inventoried_not_exempt(tmp_path):
    """Only the root ``.openadapt-sanitization.json`` is metadata. A file of
    that name added deeper after sanitization reached the approved archive
    with no hash check or rescan."""
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    (dest / "frames" / MANIFEST_NAME).write_text(
        '{"patient": "PATIENT_MRN_999111"}', encoding="utf-8"
    )
    with pytest.raises(SanitizationError, match="not fully inventoried"):
        approve_derivative(dest, source=source, reviewer="alice")
    assert not approved_archive_path(dest).exists()


def test_the_approved_archive_holds_only_the_verified_inventory(tmp_path):
    dest, approval, archive = _approved_recording(tmp_path)
    manifest = json.loads((dest / MANIFEST_NAME).read_text(encoding="utf-8"))
    with zipfile.ZipFile(archive) as zf:
        names = set(zf.namelist())
    assert names == {entry["path"] for entry in manifest["files"]} | {MANIFEST_NAME}


def test_a_root_sanitization_manifest_with_a_repeated_key_is_refused(tmp_path):
    """``json.loads`` kept the last value, so the parsed manifest (and its
    hash) stayed valid while the archive copied the raw bytes holding the
    discarded value."""
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    path = dest / MANIFEST_NAME
    text = path.read_text(encoding="utf-8")
    assert text.startswith("{\n")
    path.write_text('{\n  "kind": "PATIENT_MRN_999111",\n' + text[2:], encoding="utf-8")
    with pytest.raises(SanitizationError, match="duplicate JSON object key") as exc:
        approve_derivative(dest, source=source, reviewer="alice")
    assert "PATIENT_MRN_999111" not in str(exc.value)
    with pytest.raises(SanitizationError, match="duplicate JSON object key"):
        load_and_verify_derivative(dest)
    assert not approved_archive_path(dest).exists()


def _phi_free_canonical_bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "bundle"
    template = bundle / "templates" / "step_000.png"
    template.parent.mkdir(parents=True)
    template.write_bytes(_png())
    workflow = Workflow(
        name="intake",
        recording_id="c770c8bdbb6c4864a5e29eec19f4bafd",
        viewport=(8, 8),
        steps=[
            Step(
                id="step_000",
                intent="open the form",
                action=ActionKind.CLICK,
                anchor=Anchor(
                    template="templates/step_000.png",
                    region=(0, 0, 8, 8),
                    click_point=(4, 4),
                ),
                expect=[
                    Postcondition(
                        kind=PostconditionKind.REGION_STABLE,
                        region=(0, 0, 8, 8),
                        phash="0000000000000000",
                        template="templates/step_000.png",
                    )
                ],
            )
        ],
    )
    workflow.save(bundle)
    (bundle / "workflow.py").write_text(render_workflow_py(workflow), encoding="utf-8")
    return bundle


def test_a_canonical_bundle_sidecar_manifest_is_parsed_strictly(tmp_path):
    """The workflow loads its embedded manifest and leaves ``manifest.json``
    unread, and sanitization copied the sidecar verbatim, so a value hidden
    behind a repeated key survived."""
    bundle = _phi_free_canonical_bundle(tmp_path)
    assert json.loads((bundle / "workflow.json").read_text()).get("manifest")
    sidecar = bundle / "manifest.json"
    text = sidecar.read_text(encoding="utf-8")
    assert text.startswith("{")
    sidecar.write_text(
        '{"PATIENT_MRN_999111": 1, "PATIENT_MRN_999111": 2, ' + text[1:],
        encoding="utf-8",
    )
    Workflow.load(bundle)  # the embedded manifest still verifies
    destination = tmp_path / "sanitized"
    with pytest.raises(SanitizationError, match="duplicate JSON object key") as exc:
        sanitize_artifact(bundle, destination, kind="bundle")
    assert "PATIENT_MRN_999111" not in str(exc.value)
    assert not destination.exists()


def test_a_canonical_bundle_sidecar_manifest_must_match_the_sealed_one(tmp_path):
    bundle = _phi_free_canonical_bundle(tmp_path)
    sidecar = bundle / "manifest.json"
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    data["note"] = "PATIENT_MRN_999111"
    sidecar.write_text(json.dumps(data), encoding="utf-8")
    destination = tmp_path / "sanitized"
    with pytest.raises(SanitizationError, match="does not match the sealed"):
        sanitize_artifact(bundle, destination, kind="bundle")
    assert not destination.exists()


def test_an_unchanged_canonical_bundle_sidecar_still_sanitizes(tmp_path):
    bundle = _phi_free_canonical_bundle(tmp_path)
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    assert (destination / "manifest.json").read_bytes() == (
        bundle / "manifest.json"
    ).read_bytes()
    approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")


def test_a_repeated_json_key_is_never_named_in_errors_or_cli_output(tmp_path, capsys):
    """A JSON key can itself be a patient identifier, and ``sanitize``
    prints the error."""
    import argparse

    from openadapt_flow.__main__ import _cmd_sanitize
    from openadapt_flow.sanitized_artifact import _load_json

    key = "PATIENT_MRN_999111"
    document = f'{{"{key}": 1, "{key}": 2}}'
    with pytest.raises(SanitizationError) as exc:
        _load_json(document)
    assert key not in str(exc.value)
    assert key not in repr(exc.value)

    source = _recording(tmp_path)
    (source / "extra.json").write_text(document, encoding="utf-8")
    code = _cmd_sanitize(
        argparse.Namespace(
            path=str(source),
            out=str(tmp_path / "sanitized"),
            kind="recording",
            redactions=None,
            overwrite=False,
        )
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "duplicate JSON object key" in captured.out
    assert key not in captured.out
    assert key not in captured.err


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_a_non_finite_json_number_is_refused(tmp_path, constant):
    from openadapt_flow.sanitized_artifact import _load_json

    with pytest.raises(SanitizationError, match="non-finite JSON number"):
        _load_json(f'{{"viewport": [1280, {constant}]}}')
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    layout_path = bundle / "templates" / "layout_fingerprint.json"
    text = json.dumps(json.loads(layout_path.read_text(encoding="utf-8")))
    assert '"viewport": [1280, 800]' in text
    layout_path.write_text(
        text.replace('"viewport": [1280, 800]', f'"viewport": [1280, {constant}]'),
        encoding="utf-8",
    )
    with pytest.raises(SanitizationError, match="non-finite JSON number"):
        sanitize_artifact(bundle, tmp_path / "sanitized", kind="bundle")


def test_a_viewport_pair_requires_finite_numbers():
    from openadapt_flow.sanitized_artifact import _is_number_pair

    assert not _is_number_pair([1280, float("inf")])
    assert not _is_number_pair([float("-inf"), 800])
    assert not _is_number_pair([float("nan"), 800])


@pytest.mark.parametrize(
    "row",
    [
        # A hex-shaped identifier in a coordinate slot.
        ["35009404e49e6eb9", "abcdef0123456789abcd", 122.0, 40, 24],
        ["35009404e49e6eb9", 52.0, 122.0, 40, "abcdef0123456789abcd"],
        # Wrong length.
        ["35009404e49e6eb9", 52.0, 122.0, 40],
        ["35009404e49e6eb9", 52.0, 122.0, 40, 24, "abcdef0123456789abcd"],
        # Not a digest first.
        ["OPAQUE_CLINIC_TOKEN", 52.0, 122.0, 40, 24],
        [52.0, 52.0, 122.0, 40, 24],
        # Booleans are not coordinates.
        ["35009404e49e6eb9", True, 122.0, 40, 24],
        "abcdef0123456789abcd",
        {"abcdef0123456789abcd": 1},
    ],
)
def test_a_malformed_scale_landmark_row_is_replaced_whole(tmp_path, row):
    """Every element of a landmark row was declared hex, so a hex-shaped
    identifier in a coordinate slot passed through."""
    from openadapt_flow.report_redaction import REDACTED

    privacy.set_text_scrubber(PresidioLikeScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    layout_path = bundle / "templates" / "layout_fingerprint.json"
    layout = json.loads(layout_path.read_text())
    layout["scale_landmarks"]["steps"]["step_002"] = [
        ["35009404e49e6eb9", 52.0, 122.0, 40, 24],
        row,
    ]
    layout_path.write_text(json.dumps(layout), encoding="utf-8")

    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")

    for rel, data in _tree(destination).items():
        assert b"abcdef0123456789abcd" not in data, rel
        assert b"OPAQUE_CLINIC_TOKEN" not in data, rel
    out_layout = json.loads(
        (destination / "templates" / "layout_fingerprint.json").read_text()
    )
    assert out_layout["scale_landmarks"]["steps"]["step_002"] == [
        ["35009404e49e6eb9", 52.0, 122.0, 40, 24],
        REDACTED,
    ]


def test_a_landmark_row_requires_a_digest_and_four_finite_numbers():
    from openadapt_flow.sanitized_artifact import _is_landmark_row

    assert _is_landmark_row(["35009404e49e6eb9", 52.0, 122.0, 40, 24])
    assert not _is_landmark_row(["35009404e49e6eb9", float("inf"), 122.0, 40, 24])
    assert not _is_landmark_row(["35009404e49e6eb9", 52.0, float("nan"), 40, 24])
    assert not _is_landmark_row(("35009404e49e6eb9", 52.0, 122.0, 40, 24))


# --- R3: strict outbound manifest, read-once archive, exact widths ---


def test_a_seventeen_digit_value_is_not_a_landmark_digest(tmp_path):
    """render_scale writes exactly 16 hex characters (an HMAC truncated by
    ``runtime.identity_template``); the digest slot accepted 16..128, so a
    17-digit record number passed as a digest."""
    from openadapt_flow.report_redaction import REDACTED
    from openadapt_flow.runtime import identity_template
    from openadapt_flow.sanitized_artifact import _is_landmark_row

    assert identity_template._DIGEST_HEX == 16
    assert len(identity_template._hash(b"salt", "label")) == 16
    assert _is_landmark_row(["35009404e49e6eb9", 52.0, 122.0, 40, 24])
    for digest in ("12345678901234567", "35009404e49e6eb90", "35009404e49e6eb"):
        assert not _is_landmark_row([digest, 52.0, 122.0, 40, 24])
    # The producer writes lowercase hex.
    assert not _is_landmark_row(["35009404E49E6EB9", 52.0, 122.0, 40, 24])

    privacy.set_text_scrubber(PresidioLikeScrubber())
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    layout_path = bundle / "templates" / "layout_fingerprint.json"
    layout = json.loads(layout_path.read_text())
    layout["scale_landmarks"]["steps"]["step_002"] = [
        ["35009404e49e6eb9", 52.0, 122.0, 40, 24],
        ["12345678901234567", 52.0, 122.0, 40, 24],
    ]
    layout_path.write_text(json.dumps(layout), encoding="utf-8")

    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")

    for rel, data in _tree(destination).items():
        assert b"12345678901234567" not in data, rel
    out_layout = json.loads(
        (destination / "templates" / "layout_fingerprint.json").read_text()
    )
    assert out_layout["scale_landmarks"]["steps"]["step_002"] == [
        ["35009404e49e6eb9", 52.0, 122.0, 40, 24],
        REDACTED,
    ]


@pytest.mark.parametrize(
    "document",
    ["1e400", "-1e400", '{"viewport": [1e400, 800]}', '{"x": [1, 2.5e999]}'],
)
def test_an_overflowing_json_float_is_refused(document):
    """``1e400`` is valid JSON syntax that ``float`` turns into infinity, and
    ``parse_constant`` never sees it."""
    from openadapt_flow.sanitized_artifact import _load_json

    with pytest.raises(SanitizationError, match="non-finite JSON number"):
        _load_json(document)
    assert _load_json('{"viewport": [1280.5, 800]}') == {"viewport": [1280.5, 800]}
    assert _load_json("1e308") == 1e308


def test_an_overflowing_viewport_float_stops_sanitization(tmp_path):
    bundle, keys = tmp_path / "bundle", tmp_path / "keys"
    _wrap_files(bundle, keys=keys)
    layout_path = bundle / "templates" / "layout_fingerprint.json"
    text = json.dumps(json.loads(layout_path.read_text(encoding="utf-8")))
    assert '"viewport": [1280, 800]' in text
    layout_path.write_text(
        text.replace('"viewport": [1280, 800]', '"viewport": [1e400, 800]'),
        encoding="utf-8",
    )
    with pytest.raises(SanitizationError, match="non-finite JSON number"):
        sanitize_artifact(bundle, tmp_path / "sanitized", kind="bundle")
    assert not (tmp_path / "sanitized").exists()


def test_json_equality_tells_booleans_from_numbers():
    from openadapt_flow.sanitized_artifact import _json_equal

    assert _json_equal(
        {"a": [1, 2.5, True, None, "x"]}, {"a": [1, 2.5, True, None, "x"]}
    )
    assert not _json_equal({"encrypted": 0}, {"encrypted": False})
    assert not _json_equal({"encrypted": 1}, {"encrypted": True})
    assert not _json_equal([1], [1.0])
    assert not _json_equal({"a": 1}, {"a": 1, "b": 2})
    assert not _json_equal([1, 2], [1])


def test_a_sidecar_manifest_boolean_written_as_a_number_is_refused(tmp_path):
    """``0 == False`` in Python, so ``"encrypted": 0`` in ``manifest.json``
    matched the sealed ``"encrypted": false`` and its bytes were copied."""
    bundle = _phi_free_canonical_bundle(tmp_path)
    sidecar = bundle / "manifest.json"
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    assert data["encrypted"] is False
    data["encrypted"] = 0
    sidecar.write_text(json.dumps(data), encoding="utf-8")
    destination = tmp_path / "sanitized"
    with pytest.raises(SanitizationError, match="does not match the sealed"):
        sanitize_artifact(bundle, destination, kind="bundle")
    assert not destination.exists()


def test_approval_rescan_refuses_a_sidecar_boolean_written_as_a_number(tmp_path):
    bundle = _phi_free_canonical_bundle(tmp_path)
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    sidecar = destination / "manifest.json"
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    data["encrypted"] = 0
    sidecar.write_text(json.dumps(data, indent=2), encoding="utf-8")
    _reinventory(destination, "manifest.json")
    with pytest.raises(SanitizationError, match="does not match the sealed"):
        approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")
    assert not approved_archive_path(destination).exists()


def _reinventory(dest: Path, rel: str) -> None:
    """Re-hash one derivative file into its manifest, as an attacker who can
    write the whole derivative directory would."""
    from openadapt_flow.sanitized_artifact import _canonical_hash, _tree_rows

    path = dest / MANIFEST_NAME
    manifest = json.loads(path.read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        if entry["path"] == rel:
            entry["derivative_sha256"] = hashlib.sha256(
                (dest / rel).read_bytes()
            ).hexdigest()
    manifest["derivative_tree_sha256"] = _canonical_hash(_tree_rows(dest))
    path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


def _edit_manifest(dest: Path, edit) -> None:
    path = dest / MANIFEST_NAME
    manifest = json.loads(path.read_text(encoding="utf-8"))
    edit(manifest)
    path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(
            lambda m: m.__setitem__("note", "PATIENT Jane Roe MRN 999111"),
            id="extra-top-level-field",
        ),
        pytest.param(
            lambda m: m["limitations"].append("PATIENT Jane Roe MRN 999111"),
            id="extra-limitation",
        ),
        pytest.param(
            lambda m: m["limitations"].__setitem__(
                0, "Reviewed for PATIENT Jane Roe MRN 999111."
            ),
            id="modified-limitation",
        ),
        pytest.param(lambda m: m.__setitem__("limitations", []), id="no-limitations"),
        pytest.param(
            lambda m: m["files"][0].__setitem__("note", "PATIENT Jane Roe MRN 999111"),
            id="extra-entry-field",
        ),
        pytest.param(
            lambda m: m["files"][0]["manual_redactions"].append(
                {"type": "text-literal", "note": "PATIENT Jane Roe MRN 999111"}
            ),
            id="free-text-redaction",
        ),
        pytest.param(
            lambda m: m.__setitem__("residual_findings", ["PATIENT Jane Roe"]),
            id="residual-finding-text",
        ),
        pytest.param(
            lambda m: m.__setitem__("created_at", "PATIENT Jane Roe MRN 999111"),
            id="free-text-timestamp",
        ),
        pytest.param(
            lambda m: m.__setitem__("updated_at", "PATIENT Jane Roe MRN 999111"),
            id="free-text-updated-at",
        ),
        pytest.param(
            lambda m: m.__setitem__(
                "approval_verification",
                {
                    "verified_at": "2026-01-01T00:00:00+00:00",
                    "method": "full-stable-rescan",
                    "file_count": 3,
                    "unresolved": 0,
                    "note": "PATIENT Jane Roe MRN 999111",
                },
            ),
            id="extra-approval-verification-field",
        ),
        pytest.param(
            lambda m: m["files"][0].__setitem__("index", True), id="boolean-index"
        ),
        pytest.param(
            lambda m: m.__setitem__("source_file_count", 3.0), id="float-count"
        ),
    ],
)
def test_the_outbound_sanitization_manifest_holds_only_sanitizer_fields(tmp_path, edit):
    """The root manifest leaves the machine in the approved archive. Unknown
    keys and arbitrary ``limitations`` text were accepted and the raw bytes
    archived, so a note holding PHI left in the approved ZIP."""
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    _edit_manifest(dest, edit)
    for action in (
        load_and_verify_derivative,
        lambda d: approve_derivative(d, source=source, reviewer="alice"),
    ):
        with pytest.raises(
            SanitizationError, match="Invalid sanitization manifest"
        ) as exc:
            action(dest)
        assert "Jane Roe" not in str(exc.value)
    assert not approved_archive_path(dest).exists()


def test_the_archived_manifest_is_regenerated_from_validated_fields(tmp_path):
    """The archive never copies the manifest's bytes from disk: a manifest
    reformatted on disk (whitespace, key order) still archives the one
    canonical serialization of its validated fields."""
    from openadapt_flow.sanitized_artifact import _LIMITATIONS

    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    manifest = sanitize_artifact(source, dest, kind="recording")
    assert manifest["limitations"] == list(_LIMITATIONS)
    approve_derivative(dest, source=source, reviewer="alice")
    path = dest / MANIFEST_NAME
    canonical = path.read_bytes()
    compact = json.dumps(json.loads(canonical), separators=(",", ":")).encode()
    assert compact != canonical
    path.write_bytes(compact)
    # The parsed manifest (and the prior approval's hash of it) is unchanged,
    # so approval keeps the disk bytes and rebuilds only the archive.
    approve_derivative(dest, source=source, reviewer="alice")
    assert path.read_bytes() == compact
    with zipfile.ZipFile(approved_archive_path(dest)) as zf:
        archived = zf.read(MANIFEST_NAME)
    assert archived == canonical
    assert json.loads(archived)["limitations"] == list(_LIMITATIONS)
    load_valid_approval(dest)


def test_the_archive_holds_the_exact_bytes_the_rescan_read(tmp_path, monkeypatch):
    """The rescan reopened each file after verification and the archive
    reopened it again, so content swapped in between the reads reached the
    ZIP unscanned. Each file is now read once and that buffer is both
    scanned and archived."""
    from openadapt_flow import sanitized_artifact as sa

    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    manifest = sanitize_artifact(source, dest, kind="recording")
    expected = {
        entry["path"]: entry["derivative_sha256"] for entry in manifest["files"]
    }
    clean = (dest / "meta.json").read_bytes()
    reads: list[str] = []
    real_read = sa._read
    real_scan = sa._scrub_structured_text

    def counting_read(path):
        reads.append(Path(path).relative_to(dest).as_posix())
        return real_read(path)

    def swap_after_scan(text, **kwargs):
        # The scan has its buffer; swap PHI onto disk for every later read.
        (dest / "meta.json").write_text('{"patient":"Jane Doe"}', encoding="utf-8")
        return real_scan(text, **kwargs)

    monkeypatch.setattr(sa, "_read", counting_read)
    monkeypatch.setattr(sa, "_scrub_structured_text", swap_after_scan)
    approve_derivative(dest, source=source, reviewer="alice")

    assert sorted(reads) == sorted(expected), "each inventoried file is read once"
    with zipfile.ZipFile(approved_archive_path(dest)) as zf:
        assert zf.read("meta.json") == clean
        for rel, digest in expected.items():
            assert hashlib.sha256(zf.read(rel)).hexdigest() == digest
    assert b"Jane Doe" in (dest / "meta.json").read_bytes()
    # The swapped file no longer matches the inventory the approval bound.
    with pytest.raises(SanitizationError, match="changed or are not fully"):
        load_valid_approval(dest)


def test_a_read_that_does_not_match_the_inventory_hash_is_refused(
    tmp_path, monkeypatch
):
    from openadapt_flow import sanitized_artifact as sa

    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    real_read = sa._read

    def swapped_read(path):
        data = real_read(path)
        if Path(path).name == "meta.json":
            return b'{"patient":"Jane Doe"}'
        return data

    monkeypatch.setattr(sa, "_read", swapped_read)
    with pytest.raises(SanitizationError, match="changed after verification"):
        approve_derivative(dest, source=source, reviewer="alice")
    assert not approved_archive_path(dest).exists()


def test_archive_members_must_be_the_verified_buffers():
    from openadapt_flow import sanitized_artifact as sa

    manifest = {"files": [{"path": "a.json", "derivative_sha256": "0" * 64}]}
    with pytest.raises(SanitizationError, match="changed after verification"):
        sa._approved_members(manifest, [("a.json", b"{}")])
    with pytest.raises(SanitizationError, match="do not match the inventory"):
        sa._approved_members(manifest, [])


def test_approval_rescan_binds_workflow_py_to_the_scanned_workflow_json(
    tmp_path, monkeypatch
):
    """``workflow.py`` is checked against a rendering of the workflow loaded
    from disk; that load must be the ``workflow.json`` the rescan read."""
    from openadapt_flow import sanitized_artifact as sa

    bundle = _phi_free_canonical_bundle(tmp_path)
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    real_load = Workflow.load

    def load_another(cls_or_path, *args, **kwargs):
        workflow = real_load(destination)
        workflow.steps[0].intent = "open the form for Jane Doe"
        return workflow

    monkeypatch.setattr(Workflow, "load", staticmethod(load_another))
    with pytest.raises(SanitizationError, match="workflow.json changed"):
        sa._rescan_derivative(destination)


def test_a_nested_approval_name_round_trips_as_content(tmp_path):
    """Only the root ``.openadapt-approval.json`` is the approval. The
    inventory archives a nested file of that name as content, so extraction
    must accept it there, or an approved archive could not be materialized."""
    source = _recording(tmp_path)
    (source / "frames" / APPROVAL_NAME).write_text(
        '{"note": "synthetic"}', encoding="utf-8"
    )
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    approval = approve_derivative(dest, source=source, reviewer="alice")
    archive = approved_archive_path(dest)
    with zipfile.ZipFile(archive) as zf:
        assert f"frames/{APPROVAL_NAME}" in zf.namelist()
        assert APPROVAL_NAME not in zf.namelist()
    record = tmp_path / "approval.json"
    record.write_text(json.dumps(approval), encoding="utf-8")
    out = tmp_path / "elsewhere" / "recording"
    assert (
        materialize_approved_derivative(archive, approval=record, destination=out)
        == approval
    )
    assert (out / "frames" / APPROVAL_NAME).is_file()
    assert load_valid_approval(out) == approval


def _solid_png(color: str, size: tuple[int, int] = (8, 8)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="PNG")
    return out.getvalue()


def _png_chunk(kind: bytes, body: bytes) -> bytes:
    import zlib

    return (
        len(body).to_bytes(4, "big")
        + kind
        + body
        + zlib.crc32(kind + body).to_bytes(4, "big")
    )


def _with_text_chunk(png: bytes, text: bytes) -> bytes:
    """Insert a ``tEXt`` chunk just before ``IEND``."""
    iend = png.rindex(b"IEND") - 4
    return png[:iend] + _png_chunk(b"tEXt", b"Comment\x00" + text) + png[iend:]


class CornerRedactingScrubber(FakeScrubber):
    """Black out the top-left corner, as a detector would over found text."""

    def scrub_image(self, image, fill_color=None):
        image = image.copy()
        ImageDraw.Draw(image).rectangle((0, 0, 3, 3), fill="black")
        return image


def test_opaque_images_with_different_pixels_are_not_equal():
    """Pillow's ``difference`` of two opaque images has alpha 0, which
    ``getbbox`` reads as empty: solid black compared equal to solid white."""
    from openadapt_flow.sanitized_artifact import _image_pixels_equal

    assert not _image_pixels_equal(_solid_png("black"), _solid_png("white"))
    assert not _image_pixels_equal(_solid_png("white"), _solid_png("white", (8, 9)))
    assert _image_pixels_equal(_solid_png("white"), _solid_png("white"))


def test_a_redacted_bundle_template_ships_its_redacted_pixels(tmp_path):
    """Exact-byte preservation compared pixels with the broken check, so the
    original template replaced the redacted one in the approved archive."""
    privacy.set_text_scrubber(CornerRedactingScrubber())
    bundle = _phi_free_canonical_bundle(tmp_path)
    original = (bundle / "templates" / "step_000.png").read_bytes()
    destination = tmp_path / "sanitized"
    manifest = sanitize_artifact(bundle, destination, kind="bundle")
    assert manifest["execution_semantics"] == "not-preserved"
    approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")
    with zipfile.ZipFile(approved_archive_path(destination)) as zf:
        shipped = zf.read("templates/step_000.png")
    assert shipped != original
    with Image.open(io.BytesIO(shipped)) as image:
        assert image.convert("RGB").getpixel((1, 1)) == (0, 0, 0)
        assert image.convert("RGB").getpixel((6, 6)) == (255, 255, 255)


def _sidecar_only_bundle(tmp_path: Path, reason: Optional[str]) -> Path:
    bundle = _phi_free_canonical_bundle(tmp_path)
    workflow_path = bundle / "workflow.json"
    document = json.loads(workflow_path.read_text(encoding="utf-8"))
    document.pop("manifest")
    workflow_path.write_text(json.dumps(document, indent=2), encoding="utf-8")
    sidecar = bundle / "manifest.json"
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    data["provenance"]["certification_invalidation_reason"] = reason
    sidecar.write_text(json.dumps(data, indent=2), encoding="utf-8")
    loaded = Workflow.load(bundle)  # the sidecar is the manifest it verifies
    assert loaded.manifest.provenance.certification_invalidation_reason == reason
    return bundle


def test_a_sidecar_only_bundle_manifest_is_scrubbed(tmp_path):
    """Without an embedded manifest, ``manifest.json`` is original content:
    it was copied unscrubbed and the rescan compared it only to itself."""
    bundle = _sidecar_only_bundle(tmp_path, "Re-recorded for Jane Doe MRN-123")
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")
    with zipfile.ZipFile(approved_archive_path(destination)) as zf:
        for name in zf.namelist():
            data = zf.read(name)
            assert b"Jane Doe" not in data, name
            assert b"MRN-123" not in data, name
    reason = json.loads((destination / "manifest.json").read_text())["provenance"][
        "certification_invalidation_reason"
    ]
    assert reason == "Re-recorded for [PERSON] [MRN]"


def test_approval_rescan_scrubs_a_sidecar_only_bundle_manifest(tmp_path):
    bundle = _sidecar_only_bundle(tmp_path, None)
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    assert "manifest" not in json.loads((destination / "workflow.json").read_text())
    sidecar = destination / "manifest.json"
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    data["provenance"]["certification_invalidation_reason"] = "Jane Doe"
    sidecar.write_text(json.dumps(data, indent=2), encoding="utf-8")
    _reinventory(destination, "manifest.json")
    with pytest.raises(SanitizationError, match="remaining identifier in manifest"):
        approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")
    assert not approved_archive_path(destination).exists()


def _rename_derivative(dest: Path, old: str, new: str) -> None:
    """Rename a derivative file and re-inventory it, as an attacker who can
    write the whole derivative directory would."""
    from openadapt_flow.sanitized_artifact import _canonical_hash, _tree_rows

    (dest / new).parent.mkdir(parents=True, exist_ok=True)
    (dest / old).rename(dest / new)
    _edit_manifest(
        dest,
        lambda m: [e.__setitem__("path", new) for e in m["files"] if e["path"] == old],
    )
    _edit_manifest(
        dest,
        lambda m: m.__setitem__(
            "derivative_tree_sha256", _canonical_hash(_tree_rows(dest))
        ),
    )


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("Jane Doe MRN-123.json", "filename sanitization"),
        ("frames/Jane Doe/notes.json", "filename sanitization"),
        ("api_key.json", "key-shaped"),
    ],
)
def test_approval_refuses_a_derivative_path_sanitization_would_rename(
    tmp_path, name, message
):
    source = _recording(tmp_path)
    (source / "notes.json").write_text('{"note": "synthetic"}', encoding="utf-8")
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    _rename_derivative(dest, "notes.json", name)
    load_and_verify_derivative(dest)  # hashes and inventory are consistent
    with pytest.raises(SanitizationError, match=message) as exc:
        approve_derivative(dest, source=source, reviewer="alice")
    assert "Jane" not in str(exc.value)
    assert not approved_archive_path(dest).exists()


def test_approval_refuses_a_text_handler_path_with_an_image_name(tmp_path):
    source = _recording(tmp_path)
    (source / "notes.json").write_text('{"note": "synthetic"}', encoding="utf-8")
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    _rename_derivative(dest, "notes.json", "notes.png")
    with pytest.raises(SanitizationError, match="verification handler"):
        approve_derivative(dest, source=source, reviewer="alice")


def test_png_container_check_accepts_only_pixel_chunks():
    from openadapt_flow.sanitized_artifact import _png_container_is_clean

    clean = _solid_png("white")
    assert _png_container_is_clean(clean)
    assert not _png_container_is_clean(clean + b"PATIENT_MRN_999111")
    assert not _png_container_is_clean(_with_text_chunk(clean, b"PATIENT_MRN_999111"))
    for kind in (b"iTXt", b"zTXt", b"eXIf", b"prVt"):
        iend = clean.rindex(b"IEND") - 4
        chunk = _png_chunk(kind, b"PATIENT_MRN_999111")
        assert not _png_container_is_clean(clean[:iend] + chunk + clean[iend:])
    corrupt = bytearray(clean)
    corrupt[-1] ^= 0xFF  # IEND's CRC
    assert not _png_container_is_clean(bytes(corrupt))
    jpeg = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(jpeg, format="JPEG")
    assert not _png_container_is_clean(jpeg.getvalue())


@pytest.mark.parametrize(
    "dirty",
    [
        pytest.param(lambda png: png + b"PATIENT_MRN_999111", id="after-IEND"),
        pytest.param(
            lambda png: _with_text_chunk(png, b"PATIENT_MRN_999111"), id="tEXt"
        ),
    ],
)
def test_sanitization_never_preserves_image_bytes_outside_the_pixels(tmp_path, dirty):
    """Exact-byte preservation trusted Pillow's ``info``, which never sees
    bytes after ``IEND``."""
    bundle = tmp_path / "bundle"
    (bundle / "templates").mkdir(parents=True)
    (bundle / "templates" / "step_000.png").write_bytes(dirty(_solid_png("white")))
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    shipped = (destination / "templates" / "step_000.png").read_bytes()
    assert b"PATIENT_MRN_999111" not in shipped
    assert _image_pixels_are(shipped, "white")
    approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")
    with zipfile.ZipFile(approved_archive_path(destination)) as zf:
        assert b"PATIENT_MRN_999111" not in zf.read("templates/step_000.png")


def _image_pixels_are(data: bytes, color: str) -> bool:
    with Image.open(io.BytesIO(data)) as image:
        expected = Image.new("RGB", image.size, color)
        return image.convert("RGB").tobytes() == expected.tobytes()


@pytest.mark.parametrize(
    "dirty",
    [
        pytest.param(lambda png: png + b"PATIENT_MRN_999111", id="after-IEND"),
        pytest.param(
            lambda png: _with_text_chunk(png, b"PATIENT_MRN_999111"), id="tEXt"
        ),
    ],
)
def test_approval_rescan_refuses_image_bytes_outside_the_pixels(tmp_path, dirty):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    frame = dest / "frames" / "before.png"
    frame.write_bytes(dirty(frame.read_bytes()))
    _reinventory(dest, "frames/before.png")
    with pytest.raises(SanitizationError, match="outside its pixels"):
        approve_derivative(dest, source=source, reviewer="alice")
    assert not approved_archive_path(dest).exists()


# -- Codex R5: image depth/palette, structural values, generated paths,
# -- binary text at approval and symlink diagnostics ----------------------------

_SIXTEEN_BIT_SHADES = (1024, 16384, 60000)


def _sixteen_bit_gray_png() -> bytes:
    image = Image.new("I;16", (len(_SIXTEEN_BIT_SHADES), 1))
    for x, value in enumerate(_SIXTEEN_BIT_SHADES):
        image.putpixel((x, 0), value)
    out = io.BytesIO()
    image.save(out, format="PNG")
    data = out.getvalue()
    assert data[24:26] == b"\x10\x00"  # IHDR: bit depth 16, grayscale
    return data


def _palette_png() -> bytes:
    """A two-color indexed PNG whose unused palette entries carry text."""
    image = Image.new("P", (8, 8), 0)
    image.putpalette(
        [255, 255, 255, 0, 0, 0] + list(b"PATIENT_MRN_999111".ljust(30, b"_"))
    )
    image.putpixel((1, 1), 1)
    out = io.BytesIO()
    image.save(out, format="PNG")
    data = out.getvalue()
    assert data[25] == 3 and b"PATIENT_MRN_999111" in data
    return data


def _with_chunks_after_ihdr(png: bytes, *chunks: bytes) -> bytes:
    ihdr_end = 8 + 12 + 13
    return png[:ihdr_end] + b"".join(chunks) + png[ihdr_end:]


def _duplicate_srgb_png() -> bytes:
    srgb = _png_chunk(b"sRGB", b"\x00")
    return _with_chunks_after_ihdr(_solid_png("white"), srgb, srgb)


def _duplicate_gama_png() -> bytes:
    gama = _png_chunk(b"gAMA", (45455).to_bytes(4, "big"))
    return _with_chunks_after_ihdr(_solid_png("white"), gama, gama)


def _gray_levels(data: bytes) -> list[int]:
    with Image.open(io.BytesIO(data)) as image:
        assert image.mode == "RGB"
        return [image.getpixel((x, 0))[0] for x in range(image.width)]


class _CapturingScrubber(FakeScrubber):
    def __init__(self):
        self.seen: list[Image.Image] = []

    def scrub_image(self, image, fill_color=None):
        self.seen.append(image.copy())
        return image


def test_sixteen_bit_gray_is_downscaled_not_clamped_for_ocr_and_output():
    """Pillow's ``convert("RGB")`` clamps 16-bit gray to 255, so OCR saw a
    blank image and the pixel comparison matched any 16-bit content."""
    from openadapt_flow.sanitized_artifact import (
        _image_pixels_equal,
        _png_container_is_clean,
    )

    png16 = _sixteen_bit_gray_png()
    expected = [value >> 8 for value in _SIXTEEN_BIT_SHADES]
    assert len(set(expected)) == len(expected)
    capturing = _CapturingScrubber()
    privacy.set_text_scrubber(capturing)
    scrubbed = privacy.scrub_image_bytes(png16, force=True)
    (seen,) = capturing.seen
    assert seen.mode == "RGB"
    assert [seen.getpixel((x, 0))[0] for x in range(seen.width)] == expected
    assert scrubbed[24:26] == b"\x08\x02"  # an 8-bit RGB PNG
    assert _gray_levels(scrubbed) == expected
    assert not _png_container_is_clean(png16)
    assert _image_pixels_equal(png16, scrubbed)
    assert not _image_pixels_equal(png16, _solid_png("white", (3, 1)))


@pytest.mark.parametrize(
    "image",
    [
        pytest.param(_sixteen_bit_gray_png, id="16-bit-gray"),
        pytest.param(_palette_png, id="indexed-palette"),
        pytest.param(_duplicate_srgb_png, id="duplicate-sRGB"),
        pytest.param(_duplicate_gama_png, id="duplicate-gAMA"),
    ],
)
def test_png_container_check_refuses_non_8bit_palette_and_repeated_chunks(image):
    from openadapt_flow.sanitized_artifact import _png_container_is_clean

    assert not _png_container_is_clean(image())


def test_png_container_check_allows_8bit_gray_rgb_and_rgba():
    from openadapt_flow.sanitized_artifact import _png_container_is_clean

    assert _png_container_is_clean(_solid_png("white"))
    rgba = io.BytesIO()
    Image.new("RGBA", (4, 4), (1, 2, 3, 4)).save(rgba, format="PNG")
    gray = io.BytesIO()
    Image.new("L", (4, 4), 7).save(gray, format="PNG")
    assert _png_container_is_clean(rgba.getvalue())
    assert _png_container_is_clean(gray.getvalue())


@pytest.mark.parametrize(
    "image",
    [
        pytest.param(_sixteen_bit_gray_png, id="16-bit-gray"),
        pytest.param(_palette_png, id="indexed-palette"),
        pytest.param(_duplicate_srgb_png, id="duplicate-sRGB"),
        pytest.param(_duplicate_gama_png, id="duplicate-gAMA"),
    ],
)
def test_sanitization_never_preserves_raw_non_8bit_palette_or_repeated_chunk_png(
    tmp_path, image
):
    original = image()
    bundle = tmp_path / "bundle"
    (bundle / "templates").mkdir(parents=True)
    (bundle / "templates" / "step_000.png").write_bytes(original)
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    shipped = (destination / "templates" / "step_000.png").read_bytes()
    assert shipped != original
    assert b"PATIENT_MRN_999111" not in shipped
    assert shipped[24] == 8 and shipped[25] in (0, 2, 6)
    if image is _sixteen_bit_gray_png:
        assert _gray_levels(shipped) == [v >> 8 for v in _SIXTEEN_BIT_SHADES]
    approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")


@pytest.mark.parametrize(
    "image",
    [
        pytest.param(_sixteen_bit_gray_png, id="16-bit-gray"),
        pytest.param(_palette_png, id="indexed-palette"),
        pytest.param(_duplicate_srgb_png, id="duplicate-sRGB"),
        pytest.param(_duplicate_gama_png, id="duplicate-gAMA"),
    ],
)
def test_approval_refuses_injected_non_8bit_palette_or_repeated_chunk_png(
    tmp_path, image
):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    (dest / "frames" / "before.png").write_bytes(image())
    _reinventory(dest, "frames/before.png")
    with pytest.raises(SanitizationError, match="outside its pixels"):
        approve_derivative(dest, source=source, reviewer="alice")
    assert not approved_archive_path(dest).exists()


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("manifest", "provenance", "compiler_version"), "Jane Doe MRN-123"),
        (("manifest", "provenance", "created_at"), "Jane Doe MRN-123"),
        (("manifest", "content_digest"), "Jane Doe MRN-123"),
        (("manifest", "provenance", "source_recording_sha256"), "Jane Doe"),
        (("steps", 0, "frame_hash"), "PATIENT 999111"),
        (("manifest", "provenance", "created_at"), "2026-12-08 Jane Doe"),
        (("manifest", "provenance", "compiler_version"), "4.2.0 Jane"),
    ],
)
def test_structural_key_suffixes_do_not_exempt_free_text_values(path, value):
    assert not _bundle_string_is_structural(path, value)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("manifest", "provenance", "compiler_version"), "4.2.0"),
        (("manifest", "provenance", "compiler_version"), "2.8.0.dev12+gabc1234"),
        (("manifest", "provenance", "compiler_version"), "v1.2.3rc1"),
        (("manifest", "provenance", "created_at"), "2026-12-08T19:00:00Z"),
        (("manifest", "provenance", "created_at"), "2026-12-08T19:00:00.123+00:00"),
        (("manifest", "provenance", "certified_at"), "2026-12-08"),
        (("manifest", "content_digest"), "a" * 64),
        (("steps", 0, "api_binding", "admission", "spec_digest"), "sha256:" + "b" * 64),
    ],
)
def test_structural_key_suffixes_keep_values_of_their_declared_form(path, value):
    assert _bundle_string_is_structural(path, value)


def _sidecar_only_bundle_with(tmp_path: Path, **provenance: str) -> Path:
    bundle = _sidecar_only_bundle(tmp_path, None)
    sidecar = bundle / "manifest.json"
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    data["provenance"].update(provenance)
    sidecar.write_text(json.dumps(data, indent=2), encoding="utf-8")
    Workflow.load(bundle)
    return bundle


def test_free_text_in_version_and_timestamp_fields_is_scrubbed(tmp_path):
    bundle = _sidecar_only_bundle_with(
        tmp_path, compiler_version="Jane Doe MRN-123", created_at="Jane Doe MRN-123"
    )
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")
    with zipfile.ZipFile(approved_archive_path(destination)) as zf:
        for name in zf.namelist():
            data = zf.read(name)
            assert b"Jane Doe" not in data, name
            assert b"MRN-123" not in data, name


def test_valid_version_and_timestamp_fields_survive_byte_for_byte(tmp_path):
    bundle = _sidecar_only_bundle_with(
        tmp_path, compiler_version="4.2.0", created_at="2026-12-08T19:00:00Z"
    )
    destination = tmp_path / "sanitized"
    manifest = sanitize_artifact(bundle, destination, kind="bundle")
    assert manifest["execution_semantics"] == "preserved"
    provenance = json.loads((destination / "manifest.json").read_text())["provenance"]
    assert provenance["compiler_version"] == "4.2.0"
    assert provenance["created_at"] == "2026-12-08T19:00:00Z"
    approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")


@pytest.mark.parametrize("field", ["compiler_version", "created_at"])
def test_approval_refuses_free_text_injected_into_a_structural_field(tmp_path, field):
    bundle = _sidecar_only_bundle_with(
        tmp_path, compiler_version="4.2.0", created_at="2026-12-08T19:00:00Z"
    )
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    sidecar = destination / "manifest.json"
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    data["provenance"][field] = "Jane Doe MRN-123"
    sidecar.write_text(json.dumps(data, indent=2), encoding="utf-8")
    _reinventory(destination, "manifest.json")
    with pytest.raises(SanitizationError, match="remaining identifier in manifest"):
        approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")
    assert not approved_archive_path(destination).exists()


def _template_bundle(tmp_path: Path) -> Path:
    """A bundle whose workflow.json names its one step (not a canonical
    bundle, so approval reads it only as scrubbed text)."""
    bundle = tmp_path / "bundle"
    (bundle / "templates").mkdir(parents=True)
    (bundle / "templates" / "step_000.png").write_bytes(_png())
    (bundle / "workflow.json").write_text(
        json.dumps({"steps": [{"id": "step_000"}]}), encoding="utf-8"
    )
    return bundle


def test_a_generated_template_path_of_a_verified_step_is_approved(tmp_path):
    bundle = _template_bundle(tmp_path)
    (bundle / "templates" / "step_007_expect.png").write_bytes(_png())
    (bundle / "workflow.json").write_text(
        json.dumps(
            {
                "steps": [{"id": "step_000"}],
                "program": {"states": {"s": {"step": {"id": "step_007"}}}},
            }
        ),
        encoding="utf-8",
    )
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    assert (destination / "templates" / "step_007_expect.png").is_file()
    approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")


@pytest.mark.parametrize(
    ("kind", "old", "new"),
    [
        ("recording", "frames/before.png", "frames/987654321_before.png"),
        ("recording", "frames/before.png", "frames/0000_after.png"),
        ("bundle", "templates/step_000.png", "templates/step_987654321.png"),
        ("bundle", "templates/step_000.png", "templates/step_987654321_expect.png"),
    ],
)
def test_approval_refuses_a_generated_looking_path_no_verified_event_names(
    tmp_path, kind, old, new
):
    """The generated-name exemption accepted any digits, so an identifier in
    a frame or template name skipped filename scrubbing."""
    source = _recording(tmp_path) if kind == "recording" else _template_bundle(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind=kind)
    _rename_derivative(dest, old, new)
    load_and_verify_derivative(dest)
    with pytest.raises(SanitizationError, match="no verified event or step") as exc:
        approve_derivative(dest, source=source, reviewer="alice")
    assert "987654321" not in str(exc.value)
    assert not approved_archive_path(dest).exists()


def test_recorded_frames_of_verified_events_keep_their_generated_names(tmp_path):
    source = tmp_path / "recording"
    (source / "frames").mkdir(parents=True)
    (source / "meta.json").write_text('{"id": "r"}', encoding="utf-8")
    (source / "events.jsonl").write_text(
        '{"i": 0, "kind": "click"}\n{"i": 1, "kind": "click"}\n', encoding="utf-8"
    )
    for name in ("0000_before", "0000_after", "0001_before", "0001_after"):
        (source / "frames" / f"{name}.png").write_bytes(_png())
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    assert (dest / "frames" / "0001_after.png").is_file()
    approve_derivative(dest, source=source, reviewer="alice")


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param("Jane Doe MRN-123".encode("utf-16-le"), id="utf-16le-no-bom"),
        pytest.param(b"%PDF-1.4 synthetic", id="pdf-signature"),
        pytest.param(b"synthetic\x00", id="nul"),
    ],
)
def test_approval_refuses_nul_or_binary_bytes_in_a_text_member(tmp_path, payload):
    """Sanitization refused NUL and binary signatures in text, but approval
    decoded a BOM-less UTF-16LE file as UTF-8 and the scrubber read
    ``J\\x00a\\x00n\\x00e`` as no name at all."""
    source = _recording(tmp_path)
    (source / "notes.txt").write_text("synthetic", encoding="utf-8")
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    (dest / "notes.txt").write_bytes(payload)
    _reinventory(dest, "notes.txt")
    with pytest.raises(SanitizationError, match="NUL/binary"):
        approve_derivative(dest, source=source, reviewer="alice")
    assert not approved_archive_path(dest).exists()


def test_sanitization_refuses_a_bomless_utf16_text_file(tmp_path):
    source = _recording(tmp_path)
    (source / "notes.txt").write_bytes("Jane Doe MRN-123".encode("utf-16-le"))
    with pytest.raises(SanitizationError, match="NUL/binary"):
        sanitize_artifact(source, tmp_path / "sanitized", kind="recording")


def test_a_derivative_symlink_error_never_names_the_link(tmp_path):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    link = dest / "Jane_Doe_MRN_999.txt"
    try:
        link.symlink_to(dest / "meta.json")
    except OSError:
        pytest.skip("symlinks unavailable on this platform")
    with pytest.raises(SanitizationError, match="symlink") as exc:
        approve_derivative(dest, source=source, reviewer="alice")
    assert "Jane_Doe" not in str(exc.value)
    assert "999" not in str(exc.value)
    assert not approved_archive_path(dest).exists()


# -- Codex R6: schema-bound exemptions, decoded NULs, semantics, pixel-only PNG --


class _TextCapturingScrubber(FakeScrubber):
    def __init__(self):
        self.texts: list[str] = []

    def scrub_text(self, text: str, is_separated: bool = False) -> str:
        self.texts.append(text)
        return super().scrub_text(text, is_separated)


@pytest.mark.parametrize(
    "path",
    [
        ("params", "scheduled_at"),
        ("steps", 0, "params", "scheduled_at"),
        ("steps", 0, "api_binding", "body_template", "scheduled_at"),
        ("steps", 0, "api_binding", "query", "created_at"),
    ],
)
def test_a_date_inside_application_data_is_not_exempted_by_its_key(path):
    assert not _bundle_string_is_structural(path, "2030-01-02")


def test_a_date_inside_workflow_params_reaches_the_scrubber(tmp_path):
    bundle = _template_bundle(tmp_path)
    (bundle / "workflow.json").write_text(
        json.dumps(
            {
                "steps": [{"id": "step_000"}],
                "params": {"scheduled_at": "2030-01-02"},
            }
        ),
        encoding="utf-8",
    )
    capturing = _TextCapturingScrubber()
    privacy.set_text_scrubber(capturing)
    sanitize_artifact(bundle, tmp_path / "sanitized", kind="bundle")
    assert "2030-01-02" in capturing.texts


@pytest.mark.parametrize("width", [16, 17, 63, 65])
def test_a_provenance_digest_of_the_wrong_width_is_not_exempted(width):
    path = ("manifest", "provenance", "source_recording_sha256")
    assert not _bundle_string_is_structural(path, "a" * width)
    assert _bundle_string_is_structural(path, "a" * 64)


@pytest.mark.parametrize("width", [16, 63, 65])
def test_a_sidecar_digest_of_the_wrong_width_is_not_exempted(width):
    path = ("provenance", "source_recording_sha256")
    assert not _bundle_string_is_structural(path, "a" * width, rel="manifest.json")
    assert _bundle_string_is_structural(path, "a" * 64, rel="manifest.json")


def test_step_ids_inside_application_data_do_not_authorize_template_names():
    from openadapt_flow.sanitized_artifact import _verified_generated_paths

    workflow = {
        "steps": [
            {
                "id": "step_000",
                "request_body": {
                    "step": {"id": "step_999111"},
                    "extra_steps": [{"id": "step_999222"}],
                },
                "api_binding": {
                    "body_template": {
                        "step": {"id": "step_999333"},
                        "steps": [{"id": "step_999444"}],
                    }
                },
            }
        ],
        "program": {"entry": "s", "states": {"s": {"step": {"id": "step_007"}}}},
    }
    raw = json.dumps(workflow).encode("utf-8")
    generated = _verified_generated_paths(
        "bundle", lambda name: raw if name == "workflow.json" else None
    )
    assert generated is not None
    assert "templates/step_000.png" in generated
    assert "templates/step_007.png" in generated
    for step_id in ("step_999111", "step_999222", "step_999333", "step_999444"):
        assert f"templates/{step_id}.png" not in generated


def test_a_template_named_by_a_request_body_step_is_not_approved(tmp_path):
    bundle = _template_bundle(tmp_path)
    (bundle / "templates" / "step_999111.png").write_bytes(_png())
    (bundle / "workflow.json").write_text(
        json.dumps(
            {
                "steps": [
                    {
                        "id": "step_000",
                        "request_body": {"step": {"id": "step_999111"}},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    destination = tmp_path / "sanitized"
    with pytest.raises(SanitizationError) as exc:
        sanitize_artifact(bundle, destination, kind="bundle")
        approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")
    assert "999111" not in str(exc.value)


_NUL_DOCUMENTS = [
    pytest.param('{"patient": "Ja\\u0000ne Doe"}', id="value"),
    pytest.param('{"Ja\\u0000ne Doe": 1}', id="key"),
    pytest.param('["Ja\\u0000ne Doe"]', id="list-item"),
    pytest.param('"Ja\\u0000ne Doe"', id="top-level"),
]


@pytest.mark.parametrize("document", _NUL_DOCUMENTS)
def test_sanitization_refuses_a_decoded_nul_in_json(tmp_path, document):
    assert "\x00" not in document
    source = _recording(tmp_path)
    (source / "meta.json").write_text(document, encoding="utf-8")
    with pytest.raises(SanitizationError, match="NUL") as exc:
        sanitize_artifact(source, tmp_path / "sanitized", kind="recording")
    assert "Ja" not in str(exc.value)


@pytest.mark.parametrize("document", _NUL_DOCUMENTS)
def test_sanitization_refuses_a_decoded_nul_in_jsonl(tmp_path, document):
    source = _recording(tmp_path)
    (source / "events.jsonl").write_text(document + "\n", encoding="utf-8")
    with pytest.raises(SanitizationError, match="NUL"):
        sanitize_artifact(source, tmp_path / "sanitized", kind="recording")


@pytest.mark.parametrize("document", _NUL_DOCUMENTS)
def test_approval_refuses_a_decoded_nul_in_json(tmp_path, document):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    (dest / "meta.json").write_text(document, encoding="utf-8")
    _reinventory(dest, "meta.json")
    with pytest.raises(SanitizationError, match="NUL"):
        approve_derivative(dest, source=source, reviewer="alice")
    assert not approved_archive_path(dest).exists()


@pytest.mark.parametrize("document", _NUL_DOCUMENTS)
def test_approval_refuses_a_decoded_nul_in_jsonl(tmp_path, document):
    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    (dest / "events.jsonl").write_text(document + "\n", encoding="utf-8")
    _reinventory(dest, "events.jsonl")
    with pytest.raises(SanitizationError, match="NUL"):
        approve_derivative(dest, source=source, reviewer="alice")
    assert not approved_archive_path(dest).exists()


def test_approval_refuses_preserved_semantics_over_a_changed_member(tmp_path):
    bundle = _template_bundle(tmp_path)
    dest = tmp_path / "sanitized"
    manifest = sanitize_artifact(bundle, dest, kind="bundle")
    assert manifest["execution_semantics"] == "preserved"
    (dest / "workflow.json").write_text(
        json.dumps({"steps": [{"id": "step_000"}], "timeout_s": 1}),
        encoding="utf-8",
    )
    _reinventory(dest, "workflow.json")
    tampered = json.loads((dest / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert tampered["execution_semantics"] == "preserved"
    with pytest.raises(SanitizationError, match="execution semantics"):
        approve_derivative(dest, source=bundle, reviewer="alice")
    assert not approved_archive_path(dest).exists()


def test_approval_refuses_preserved_semantics_even_with_changed_flags(tmp_path):
    bundle = _template_bundle(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(bundle, dest, kind="bundle")
    (dest / "workflow.json").write_text(
        json.dumps({"steps": [{"id": "step_000"}], "timeout_s": 1}),
        encoding="utf-8",
    )
    _reinventory(dest, "workflow.json")

    def mark_changed(manifest):
        for entry in manifest["files"]:
            if entry["path"] == "workflow.json":
                entry["changed"] = True

    _edit_manifest(dest, mark_changed)
    with pytest.raises(SanitizationError, match="execution semantics"):
        approve_derivative(dest, source=bundle, reviewer="alice")


def test_approval_accepts_recomputed_semantics_of_honest_derivatives(tmp_path):
    bundle = _template_bundle(tmp_path)
    dest = tmp_path / "bundle-sanitized"
    assert sanitize_artifact(bundle, dest, kind="bundle")["execution_semantics"] == (
        "preserved"
    )
    approve_derivative(dest, source=bundle, reviewer="alice")
    recording = _recording(tmp_path)
    rec_dest = tmp_path / "recording-sanitized"
    rec_manifest = sanitize_artifact(recording, rec_dest, kind="recording")
    assert rec_manifest["execution_semantics"] == (
        "requires-parameterization-validation"
    )
    approve_derivative(rec_dest, source=recording, reviewer="alice")


def _chrm_png() -> bytes:
    return _with_chunks_after_ihdr(
        _solid_png("white"), _png_chunk(b"cHRM", b"PATIENT_MRN_999111_Jane_Doe_0000")
    )


@pytest.mark.parametrize(
    "chunk",
    [
        pytest.param(_png_chunk(b"cHRM", bytes(32)), id="cHRM"),
        pytest.param(_png_chunk(b"sRGB", b"\x00"), id="sRGB"),
        pytest.param(_png_chunk(b"gAMA", (45455).to_bytes(4, "big")), id="gAMA"),
        pytest.param(_png_chunk(b"pHYs", bytes(9)), id="pHYs"),
        pytest.param(_png_chunk(b"tRNS", bytes(6)), id="tRNS"),
    ],
)
def test_png_container_check_allows_only_pixel_chunks(chunk):
    from openadapt_flow.sanitized_artifact import _png_container_is_clean

    assert not _png_container_is_clean(
        _with_chunks_after_ihdr(_solid_png("white"), chunk)
    )
    assert _png_container_is_clean(_solid_png("white"))


def test_a_template_with_a_chrm_chunk_is_re_encoded_pixel_only(tmp_path):
    from openadapt_flow.sanitized_artifact import _png_container_is_clean

    bundle = _template_bundle(tmp_path)
    (bundle / "templates" / "step_000.png").write_bytes(_chrm_png())
    dest = tmp_path / "sanitized"
    sanitize_artifact(bundle, dest, kind="bundle")
    out = (dest / "templates" / "step_000.png").read_bytes()
    assert b"cHRM" not in out
    assert b"PATIENT_MRN" not in out
    assert _png_container_is_clean(out)
    approve_derivative(dest, source=bundle, reviewer="alice")


def test_approval_refuses_a_template_carrying_a_chrm_chunk(tmp_path):
    bundle = _template_bundle(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(bundle, dest, kind="bundle")
    (dest / "templates" / "step_000.png").write_bytes(_chrm_png())
    _reinventory(dest, "templates/step_000.png")
    with pytest.raises(SanitizationError, match="outside its pixels"):
        approve_derivative(dest, source=bundle, reviewer="alice")
    assert not approved_archive_path(dest).exists()


def _color_key_png() -> bytes:
    out = io.BytesIO()
    image = Image.new("RGB", (2, 2), (255, 255, 255))
    image.putpixel((0, 0), (10, 20, 30))
    image.save(out, format="PNG", transparency=(255, 255, 255))
    data = out.getvalue()
    assert b"tRNS" in data
    return data


def test_privacy_re_encoding_drops_color_key_transparency():
    from openadapt_flow.sanitized_artifact import _png_container_is_clean

    scrubbed = privacy.scrub_image_bytes(_color_key_png(), force=True)
    assert b"tRNS" not in scrubbed
    assert _png_container_is_clean(scrubbed)
    outbound = privacy.scrub_outbound_image(_color_key_png(), FakeScrubber())
    assert b"tRNS" not in outbound
    assert _png_container_is_clean(outbound)


@pytest.mark.parametrize("kind", ["recording", "bundle"])
def test_a_color_key_swatch_sanitizes_to_an_approvable_png(tmp_path, kind):
    from openadapt_flow.sanitized_artifact import _png_container_is_clean

    if kind == "recording":
        source = _recording(tmp_path)
        rel = "frames/before.png"
    else:
        source = _template_bundle(tmp_path)
        rel = "templates/step_000.png"
    (source / rel).write_bytes(_color_key_png())
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind=kind)
    out = (dest / rel).read_bytes()
    assert b"tRNS" not in out
    assert _png_container_is_clean(out)
    approve_derivative(dest, source=source, reviewer="alice")


def test_a_phi_named_symlink_in_the_source_is_refused_without_its_name(tmp_path):
    source = _recording(tmp_path)
    (source / "Jane_Doe_MRN_999.zip").symlink_to(source / "meta.json")
    with pytest.raises(SanitizationError, match="symlink") as exc:
        sanitize_artifact(source, tmp_path / "sanitized", kind="recording")
    assert "Jane_Doe" not in str(exc.value)
    assert "999" not in str(exc.value)


def test_a_phi_named_symlink_in_an_approved_archive_is_refused_without_its_name(
    tmp_path,
):
    from openadapt_flow.sanitized_artifact import _extract_approved_archive

    archive = tmp_path / "approved.zip"
    info = zipfile.ZipInfo("Jane_Doe_MRN_999.txt")
    info.external_attr = 0o120777 << 16
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(info, "meta.json")
    target = tmp_path / "out"
    target.mkdir()
    with pytest.raises(SanitizationError, match="symlink") as exc:
        _extract_approved_archive(archive, target)
    assert "Jane_Doe" not in str(exc.value)
    assert "999" not in str(exc.value)


def test_approval_hashes_each_source_file_exactly_once(tmp_path, monkeypatch):
    """The tree check and the per-file semantics check read the source
    separately, so a file swapped between the reads passed both."""
    from openadapt_flow import sanitized_artifact

    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    hashed: list[Path] = []
    real = sanitized_artifact._sha256_file

    def counting(path):
        if Path(path).is_relative_to(source):
            hashed.append(Path(path))
        return real(path)

    monkeypatch.setattr(sanitized_artifact, "_sha256_file", counting)
    approve_derivative(dest, source=source, reviewer="alice")
    assert sorted(hashed) == sorted(p for p in source.rglob("*") if p.is_file())


def test_approval_semantics_use_the_verified_source_inventory(tmp_path, monkeypatch):
    """A source file changed after the tree hash was checked never reaches
    the per-file semantics check: that check uses the verified hashes."""
    from openadapt_flow import sanitized_artifact

    source = _recording(tmp_path)
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    real = sanitized_artifact._source_files
    calls = 0

    def mutating(src):
        nonlocal calls
        files = real(src)
        if Path(src) == source:
            calls += 1
            if calls == 2:
                (source / "events.jsonl").write_text('{"text":"swapped"}\n')
        return files

    monkeypatch.setattr(sanitized_artifact, "_source_files", mutating)
    approve_derivative(dest, source=source, reviewer="alice")
    assert calls == 1


def test_approval_refuses_two_entries_sharing_a_derivative_path(tmp_path):
    from openadapt_flow.sanitized_artifact import _canonical_hash, _tree_rows

    source = _recording(tmp_path)
    (source / "a.txt").write_text("synthetic a", encoding="utf-8")
    (source / "b.txt").write_text("synthetic b", encoding="utf-8")
    dest = tmp_path / "sanitized"
    sanitize_artifact(source, dest, kind="recording")
    (dest / "b.txt").unlink()

    def point_b_at_a(manifest):
        by_path = {entry["path"]: entry for entry in manifest["files"]}
        by_path["b.txt"].update(
            path="a.txt",
            derivative_sha256=by_path["a.txt"]["derivative_sha256"],
            renamed=True,
            changed=True,
        )
        manifest["execution_semantics"] = "requires-parameterization-validation"
        manifest["derivative_tree_sha256"] = _canonical_hash(_tree_rows(dest))

    _edit_manifest(dest, point_b_at_a)
    with pytest.raises(SanitizationError):
        approve_derivative(dest, source=source, reviewer="alice")
    assert not approved_archive_path(dest).exists()


class _RedactingScrubber(FakeScrubber):
    def __init__(self, replacements: dict[str, str]):
        self.replacements = replacements

    def scrub_text(self, text: str, is_separated: bool = False) -> str:
        for old, new in self.replacements.items():
            text = text.replace(old, new)
        return text


@pytest.mark.parametrize("value", ["step:MRN-123", "step::MRN-123", "state:MRN-123"])
def test_free_text_after_a_step_id_prefix_is_scrubbed(tmp_path, value):
    assert not _bundle_string_is_structural(("steps", 0, "id"), value)
    privacy.set_text_scrubber(_RedactingScrubber({"MRN-123": "[MRN]"}))
    bundle = _template_bundle(tmp_path)
    (bundle / "workflow.json").write_text(
        json.dumps({"steps": [{"id": "step_000"}, {"id": value}]}), encoding="utf-8"
    )
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    steps = json.loads((destination / "workflow.json").read_text())["steps"]
    assert steps[0]["id"] == "step_000"
    assert steps[1]["id"] == value.replace("MRN-123", "[MRN]")


@pytest.mark.parametrize("value", ["step_007", "s::step_007"])
def test_generated_step_and_state_ids_stay_exempt(value):
    assert _bundle_string_is_structural(("steps", 0, "id"), value)


_TOKEN = ("steps", 0, "anchor", "identity_template")


@pytest.mark.parametrize(
    "path",
    [
        (*_TOKEN, "tokens", 0, "c"),
        (*_TOKEN, "tokens", 0, "r"),
        (*_TOKEN, "punctuation_body_keys", "0"),
    ],
)
@pytest.mark.parametrize("digits", [15, 17, 31, 32])
def test_token_hashes_must_be_exactly_sixteen_hex(path, digits):
    """The writer emits 16 hex characters; a longer decimal identifier in a
    token hash slot reaches the scrubber."""
    assert not _bundle_string_is_structural(path, "9" * digits)
    assert _bundle_string_is_structural(path, "c8f8346efd9dd8de")
    assert not _bundle_string_is_structural(path, "C8F8346EFD9DD8DE")


def test_a_data_container_key_named_like_a_schema_field_is_scrubbed(tmp_path):
    from openadapt_flow.sanitized_artifact import _json_key_is_structural

    assert not _json_key_is_structural("bundle", "steps", ("params",))
    assert _json_key_is_structural("bundle", "steps", ())
    privacy.set_text_scrubber(_RedactingScrubber({"steps": "<KEY>"}))
    bundle = _template_bundle(tmp_path)
    (bundle / "workflow.json").write_text(
        json.dumps({"steps": [{"id": "step_000"}], "params": {"steps": "example"}}),
        encoding="utf-8",
    )
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    workflow = json.loads((destination / "workflow.json").read_text())
    assert workflow["steps"] == [{"id": "step_000"}]
    assert workflow["params"] == {"<KEY>": "example"}


def test_a_program_state_named_like_a_data_container_binds_its_template(tmp_path):
    """State names are map keys, not fields: a state named ``inputs`` still
    owns its step's template."""
    from openadapt_flow.sanitized_artifact import _verified_generated_paths

    workflow = {
        "steps": [{"id": "step_000"}],
        "program": {
            "entry": "inputs",
            "states": {"inputs": {"step": {"id": "step_007"}}},
        },
    }
    raw = json.dumps(workflow).encode("utf-8")
    generated = _verified_generated_paths(
        "bundle", lambda name: raw if name == "workflow.json" else None
    )
    assert generated is not None
    assert "templates/step_007.png" in generated

    bundle = _template_bundle(tmp_path)
    (bundle / "templates" / "step_007.png").write_bytes(_png())
    (bundle / "workflow.json").write_text(json.dumps(workflow), encoding="utf-8")
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    assert (destination / "templates" / "step_007.png").is_file()
    approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")


@pytest.mark.parametrize(
    ("name", "symlink"),
    [
        ("Jane_Doe_MRN_999/", True),
        ("Jane_Doe_MRN_999", True),
        ("../Jane_Doe_MRN_999.json", False),
        ("Jane_Doe_MRN_999/", False),
    ],
)
def test_archive_extraction_never_names_an_unsafe_member(tmp_path, name, symlink):
    from openadapt_flow.sanitized_artifact import _extract_approved_archive

    hostile = tmp_path / "hostile.zip"
    with zipfile.ZipFile(hostile, "w") as zf:
        info = zipfile.ZipInfo(name)
        if symlink:
            info.external_attr = (0o120777 << 16) | 0x20
        zf.writestr(info, "target")
    with pytest.raises(SanitizationError) as exc:
        _extract_approved_archive(hostile, tmp_path / "out")
    if symlink:
        assert "symlink" in str(exc.value)
    assert "Jane_Doe" not in str(exc.value)
    assert "999" not in str(exc.value)


@pytest.mark.parametrize("value", ["1234567890123456789", "STEP_007", "S::STEP_007"])
@pytest.mark.parametrize(
    "path",
    [
        ("steps", 0, "id"),
        ("program", "states", "s", "id"),
        ("qualification", "identity_policies", "step_000", "step_id"),
    ],
)
def test_step_ids_are_exempt_only_in_their_generated_form(path, value):
    assert not _bundle_string_is_structural(path, value)


def test_a_decimal_or_uppercase_step_id_reaches_the_scrubber(tmp_path):
    privacy.set_text_scrubber(
        _RedactingScrubber({"1234567890123456789": "[ID]", "STEP_007": "[ID]"})
    )
    bundle = _template_bundle(tmp_path)
    (bundle / "workflow.json").write_text(
        json.dumps(
            {
                "steps": [
                    {"id": "step_000"},
                    {"id": "1234567890123456789"},
                    {"id": "STEP_007"},
                ]
            }
        ),
        encoding="utf-8",
    )
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    steps = json.loads((destination / "workflow.json").read_text())["steps"]
    assert [step["id"] for step in steps] == ["step_000", "[ID]", "[ID]"]


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ("c770c8bdbb6c4864a5e29eec19f4bafd", True),
        ("f6d239d0-0b5e-440f-b794-bbe69cc01115", True),
        ("a" * 64, True),
        ("1234567890123456789", False),
        ("9" * 16, False),
        ("C770C8BDBB6C4864A5E29EEC19F4BAFD", False),
        ("F6D239D0-0B5E-440F-B794-BBE69CC01115", False),
    ],
)
def test_recording_ids_are_exempt_only_as_a_uuid_or_digest(value, kept):
    assert _bundle_string_is_structural(("recording_id",), value) is kept


@pytest.mark.parametrize(
    ("path", "kept"),
    [
        (("steps", 0, "anchor", "identity_template", "structured"), "a1" * 8),
        (("steps", 0, "anchor", "identity_template", "salt"), "a1" * 16),
        (("steps", 0, "expect", 0, "phash"), "a1" * 8),
    ],
)
def test_writer_hex_fields_are_exempt_only_at_their_exact_width(path, kept):
    assert _bundle_string_is_structural(path, kept)
    assert not _bundle_string_is_structural(path, "9" * 19)
    assert not _bundle_string_is_structural(path, kept + "a1")
    assert not _bundle_string_is_structural(path, kept.upper())


def test_a_decimal_number_in_a_writer_hex_field_reaches_the_scrubber(tmp_path):
    privacy.set_text_scrubber(_RedactingScrubber({"9" * 19: "[NUM]"}))
    bundle = _template_bundle(tmp_path)
    (bundle / "workflow.json").write_text(
        json.dumps(
            {
                "steps": [
                    {
                        "id": "step_000",
                        "anchor": {
                            "identity_template": {
                                "structured": "9" * 19,
                                "salt": "9" * 19,
                            }
                        },
                        "expect": [{"phash": "9" * 19}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    (step,) = json.loads((destination / "workflow.json").read_text())["steps"]
    assert step["anchor"]["identity_template"] == {
        "structured": "[NUM]",
        "salt": "[NUM]",
    }
    assert step["expect"] == [{"phash": "[NUM]"}]
    approve_derivative(destination, source=bundle, reviewer="privacy-reviewer")


_OBSERVER = ("qualification", "environment", "environment_observer_id")


def test_builtin_observer_ids_match_their_owners():
    from openadapt_flow.qualification_web_session import (
        SIGNED_IN_WEB_SESSION_OBSERVER_ID,
    )
    from openadapt_flow.qualify.environment import WEB_OBSERVER_ID
    from openadapt_flow.qualify.windows import WINDOWS_OBSERVER_ID
    from openadapt_flow.sanitized_artifact import _BUILTIN_ENVIRONMENT_OBSERVER_IDS

    assert _BUILTIN_ENVIRONMENT_OBSERVER_IDS == {
        WEB_OBSERVER_ID,
        WINDOWS_OBSERVER_ID,
        SIGNED_IN_WEB_SESSION_OBSERVER_ID,
    }


def test_a_backend_observer_id_stays_exempt():
    from openadapt_flow.qualification_environment import (
        BackendQualificationEnvironmentObserver,
    )

    observed = BackendQualificationEnvironmentObserver(object()).observer_id
    assert _bundle_string_is_structural(_OBSERVER, observed)


@pytest.mark.parametrize(
    "value", ["MRN-123", "backend:MRN-123", "backend:Jane_Doe", "fixture-observer"]
)
def test_a_custom_observer_id_is_not_exempt(value):
    assert not _bundle_string_is_structural(_OBSERVER, value)


def test_a_custom_observer_id_reaches_the_scrubber(tmp_path):
    privacy.set_text_scrubber(_RedactingScrubber({"MRN-123": "[MRN]"}))
    bundle = _template_bundle(tmp_path)
    (bundle / "workflow.json").write_text(
        json.dumps(
            {
                "steps": [{"id": "step_000"}],
                "qualification": {
                    "environment": {"environment_observer_id": "MRN-123"}
                },
            }
        ),
        encoding="utf-8",
    )
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    workflow = json.loads((destination / "workflow.json").read_text())
    assert workflow["qualification"]["environment"] == {
        "environment_observer_id": "[MRN]"
    }


_SIGNAL_KEY = "structured|exact|"


def test_a_signal_hash_key_inside_a_request_body_is_not_exempt():
    from openadapt_flow.sanitized_artifact import _json_key_is_structural

    declared = ("steps", 0, "anchor", "identity_template", "signal_hashes")
    assert _json_key_is_structural("bundle", _SIGNAL_KEY, declared)
    body = ("steps", 0, "api_binding", "body_template", "signal_hashes")
    assert not _json_key_is_structural("bundle", _SIGNAL_KEY, body)


def test_a_program_state_named_signal_hashes_keeps_its_declared_fields():
    from openadapt_flow.sanitized_artifact import _json_key_is_structural

    state = ("program", "states", "signal_hashes")
    assert _json_key_is_structural("bundle", "step", state)
    assert not _json_key_is_structural("bundle", _SIGNAL_KEY, state)


def test_signal_hash_keys_in_a_request_body_reach_the_scrubber(tmp_path):
    privacy.set_text_scrubber(_RedactingScrubber({"structured": "<KEY>"}))
    bundle = _template_bundle(tmp_path)
    (bundle / "workflow.json").write_text(
        json.dumps(
            {
                "steps": [
                    {
                        "id": "step_000",
                        "api_binding": {
                            "body_template": {"signal_hashes": {_SIGNAL_KEY: "x"}}
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    (step,) = json.loads((destination / "workflow.json").read_text())["steps"]
    assert step["api_binding"]["body_template"]["signal_hashes"] == {
        "<KEY>|exact|": "x"
    }


def test_keys_of_an_undeclared_json_file_reach_the_scrubber(tmp_path):
    from openadapt_flow.sanitized_artifact import _json_key_is_structural

    assert not _json_key_is_structural("bundle", "steps", ("custom",), rel="extra.json")
    assert not _json_key_is_structural("bundle", "steps", (), rel="extra.json")
    privacy.set_text_scrubber(_RedactingScrubber({"steps": "<KEY>"}))
    bundle = _template_bundle(tmp_path)
    (bundle / "extra.json").write_text(
        json.dumps({"custom": {"steps": "val"}}), encoding="utf-8"
    )
    destination = tmp_path / "sanitized"
    sanitize_artifact(bundle, destination, kind="bundle")
    assert json.loads((destination / "extra.json").read_text()) == {
        "custom": {"<KEY>": "val"}
    }
