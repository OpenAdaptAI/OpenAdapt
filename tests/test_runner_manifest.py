"""Tests for stripped openadapt-runner artifact manifest and upgrade/rollback state gate."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest

from openadapt.dispatch_journal import DispatchJournal
from openadapt.runner_manifest import (
    DEFAULT_ALLOWED_RUNNER_MODULES,
    OptionalVisionModule,
    RunnerArtifactManifest,
    RunnerManifestError,
    sign_runner_manifest,
    snapshot_runner_state,
    verify_runner_artifact_tree,
    verify_runner_manifest,
    verify_upgrade_preserves_state,
)
from openadapt.workflow_pack import PackWatermarkStore
from openadapt.workstation_profile import generate_ed25519_keypair


def test_runner_manifest_sign_and_verify() -> None:
    priv, pub = generate_ed25519_keypair()
    other_priv, _ = generate_ed25519_keypair()
    manifest = RunnerArtifactManifest(runner_version="1.2.3")
    signed = sign_runner_manifest(manifest, priv, key_id="release-key-1")

    verified = verify_runner_manifest(signed, {"release-key-1": pub})
    assert verified.runner_version == "1.2.3"

    tampered = sign_runner_manifest(manifest, other_priv, key_id="release-key-1")
    with pytest.raises(RunnerManifestError) as exc_info:
        verify_runner_manifest(tampered, {"release-key-1": pub})
    assert exc_info.value.reason_code == "invalid_signature"


def test_verify_runner_artifact_tree_admits_stripped_and_rejects_forbidden() -> None:
    manifest = RunnerArtifactManifest(runner_version="1.0.0")
    clean_report = verify_runner_artifact_tree(
        [
            "openadapt.runner_transport",
            "openadapt.native_surface_drivers",
            "openadapt.workflow_pack_executor",
            "openadapt.dispatch_journal",
            "openadapt_desktop.hosted_runner",
        ],
        manifest,
    )
    assert clean_report.admitted is True
    assert clean_report.violations == ()

    # Forbidden modules must be rejected (including submodules like pynput.keyboard)
    dirty_report = verify_runner_artifact_tree(
        [
            "openadapt.runner_transport",
            "pynput.keyboard",
            "openadapt_capture.recorder",
            "authoring_ui.editor",
            "keyhooks",
        ],
        manifest,
    )
    assert dirty_report.admitted is False
    assert "pynput.keyboard" in dirty_report.forbidden_found
    assert "openadapt_capture.recorder" in dirty_report.forbidden_found
    assert "authoring_ui.editor" in dirty_report.forbidden_found
    assert "keyhooks" in dirty_report.forbidden_found

    # Unlisted modules must be rejected
    unlisted_report = verify_runner_artifact_tree(
        list(DEFAULT_ALLOWED_RUNNER_MODULES[:3]) + ["rogue_extension.loader"],
        manifest,
    )
    assert unlisted_report.admitted is False
    assert unlisted_report.unlisted_found == ("rogue_extension.loader",)


def test_verify_runner_artifact_tree_optional_vision_module_digest_and_signature() -> (
    None
):
    vision_priv, vision_pub = generate_ed25519_keypair()
    vision_bytes = b"compiled-vision-wheel-bytes-v2"
    vision_sha = hashlib.sha256(vision_bytes).hexdigest()
    vision_sig = base64.b64encode(vision_priv.sign(vision_bytes)).decode("ascii")

    manifest = RunnerArtifactManifest(
        runner_version="1.0.0",
        optional_vision_module=OptionalVisionModule(
            module_name="openadapt_vision",
            version="2.0.0",
            sha256=vision_sha,
            key_id="vision-key-1",
            signature_b64=vision_sig,
        ),
    )
    installed = ["openadapt.runner_transport", "openadapt_vision.detector"]

    ok_report = verify_runner_artifact_tree(
        installed,
        manifest,
        vision_module_bytes=vision_bytes,
        vision_trusted_keys={"vision-key-1": vision_pub},
    )
    assert ok_report.admitted is True
    assert ok_report.vision_module_present is True
    assert ok_report.vision_module_digest_matched is True

    # Missing bytes fails closed
    missing_bytes = verify_runner_artifact_tree(installed, manifest)
    assert missing_bytes.admitted is False
    assert "vision_module_bytes_missing" in missing_bytes.violations

    # Tampered bytes fails closed
    tampered_bytes = verify_runner_artifact_tree(
        installed,
        manifest,
        vision_module_bytes=b"tampered",
        vision_trusted_keys={"vision-key-1": vision_pub},
    )
    assert tampered_bytes.admitted is False
    assert tampered_bytes.vision_module_digest_matched is False
    assert any(
        v.startswith("vision_module_digest_mismatch") for v in tampered_bytes.violations
    )


def test_verify_upgrade_preserves_state_holds_watermarks_and_revocations(
    tmp_path: Path,
) -> None:
    journal_path = tmp_path / "dispatch_journal.sqlite3"
    watermark_path = tmp_path / "watermarks.sqlite3"
    revocations_path = tmp_path / "revocations.json"

    # Seed pre-upgrade state: active uncertain hold, pack/profile watermarks, revocations
    with DispatchJournal(journal_path) as journal:
        journal.begin_dispatch(
            operation_id="op-hold-1",
            tenant_id="tenant-a",
            entity_id="entity-99",
            intent_sha256=hashlib.sha256(b"intent-1").hexdigest(),
            pre_state_sha256=hashlib.sha256(b"pre-1").hexdigest(),
            expected_post_state_sha256=hashlib.sha256(b"post-1").hexdigest(),
            owner_boot_id="boot-pre-upgrade",
            lease_epoch=1,
        )
        journal.mark_uncertain("op-hold-1", reason="timeout_during_dispatch")

    with PackWatermarkStore(watermark_path) as wm:
        wm.advance_pack_serial("acme.pack.alpha", 7)
        wm.advance_profile_revision("acme-profile", 4)

    revocations_path.write_text(
        json.dumps(
            {
                "payload": {
                    "revoked_runner_ids": ["runner-revoked-1"],
                    "revoked_pack_ids": ["acme.pack.bad"],
                }
            }
        ),
        encoding="utf-8",
    )

    pre_snapshot = snapshot_runner_state(
        journal_path,
        watermark_path,
        revocations_path=revocations_path,
    )
    assert pre_snapshot.active_hold_operation_ids == ("op-hold-1",)
    assert pre_snapshot.watermarks["pack:acme.pack.alpha"] == 7
    assert pre_snapshot.watermarks["profile:acme-profile"] == 4
    assert "runner-revoked-1" in pre_snapshot.revoked_ids

    # Simulate clean upgrade / rollback where persistent data dir is preserved
    ok_report = verify_upgrade_preserves_state(
        journal_path,
        watermark_path,
        expected_snapshot=pre_snapshot,
        revocations_path=revocations_path,
    )
    assert ok_report.preserved is True
    assert ok_report.violations == ()

    # Simulate broken rollback that wipes revocations and resets watermark DB
    revocations_path.write_text(
        json.dumps({"payload": {"revoked_runner_ids": [], "revoked_pack_ids": []}}),
        encoding="utf-8",
    )
    watermark_path.unlink()
    with PackWatermarkStore(watermark_path) as wm:
        wm.advance_pack_serial("acme.pack.alpha", 2)  # downgraded from 7 -> 2

    broken_report = verify_upgrade_preserves_state(
        journal_path,
        watermark_path,
        expected_snapshot=pre_snapshot,
        revocations_path=revocations_path,
    )
    assert broken_report.preserved is False
    assert "pack:acme.pack.alpha" in broken_report.downgraded_watermarks
    assert "profile:acme-profile" in broken_report.downgraded_watermarks
    assert "runner-revoked-1" in broken_report.missing_revoked_ids


def test_narrowed_recorder_ban_allows_flow_recorder_but_bans_capture_and_pynput() -> (
    None
):
    manifest = RunnerArtifactManifest(runner_version="1.0.0")
    ok_report = verify_runner_artifact_tree(
        [
            "openadapt.flow_governance_shell",
            "openadapt.extract_snapshot_adapter",
            "openadapt.runner_cli",
            "openadapt_desktop.governed_dispatch",
            "openadapt_flow.recorder",
        ],
        manifest,
    )
    assert ok_report.admitted is True
    assert ok_report.forbidden_found == ()

    bad_report = verify_runner_artifact_tree(
        [
            "openadapt_flow.recorder",
            "openadapt_capture.recorder",
            "pynput.mouse",
        ],
        manifest,
    )
    assert bad_report.admitted is False
    assert "openadapt_capture.recorder" in bad_report.forbidden_found
    assert "pynput.mouse" in bad_report.forbidden_found
    assert "openadapt_flow.recorder" not in bad_report.forbidden_found
