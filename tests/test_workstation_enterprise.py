"""Comprehensive unit and integration tests for OpenAdapt enterprise workstation primitives."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from openadapt.workstation_control import (
    DIAGNOSTIC_ALLOWLIST_KEYS,
    LocalControlClient,
    LocalControlServer,
    WorkstationControlRuntime,
    validate_unix_socket_path,
)
from openadapt.workstation_guard import WorkstationGuard
from openadapt.workstation_profile import (
    UPDATE_BLOCKED_STATES,
    BrandingPolicy,
    CapabilityFlags,
    ControlPlanePolicy,
    GuardPolicy,
    ProfileVerificationError,
    UpdateAdmissionPolicy,
    UpdateManifestPayload,
    UpdatePolicy,
    WorkstationMode,
    WorkstationProfile,
    generate_ed25519_keypair,
    intersect_effective_policy,
    reference_accounts_payable_profile,
    reference_regulated_runner_profile,
    sign_update_manifest,
    sign_workstation_profile,
    verify_workstation_profile,
)

_NOW_VALID = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)


def _make_sample_profile(
    endpoint_key: str,
    *,
    revision: int = 2,
    mode: WorkstationMode = WorkstationMode.WORKSTATION_RUNNER,
) -> WorkstationProfile:
    base = reference_accounts_payable_profile(endpoint_key)
    return base.model_copy(update={"revision": revision, "mode": mode})


# ---------------------------------------------------------------------------
# 1. WorkstationProfile: Ed25519 sign/verify, validation, proxy/CA, intersection
# ---------------------------------------------------------------------------


def test_profile_ed25519_sign_and_verify_roundtrip() -> None:
    priv, pub = generate_ed25519_keypair()
    profile = _make_sample_profile(pub, revision=3)
    signed = sign_workstation_profile(profile, priv, key_id="corp-k1")

    verified = verify_workstation_profile(
        signed,
        {"corp-k1": pub},
        min_revision=3,
        now=_NOW_VALID,
    )
    assert verified == profile


def test_profile_tamper_rejected() -> None:
    priv, pub = generate_ed25519_keypair()
    profile = _make_sample_profile(pub, revision=2)
    signed = sign_workstation_profile(profile, priv, key_id="corp-k1")

    tampered_profile = profile.model_copy(update={"revision": 99})
    tampered_signed = signed.model_copy(update={"profile": tampered_profile})

    with pytest.raises(ProfileVerificationError) as exc_info:
        verify_workstation_profile(tampered_signed, {"corp-k1": pub}, now=_NOW_VALID)
    assert exc_info.value.reason_code == "invalid_signature"


def test_profile_expiry_rejected() -> None:
    priv, pub = generate_ed25519_keypair()
    profile = _make_sample_profile(pub)
    signed = sign_workstation_profile(profile, priv, key_id="corp-k1")

    after_expiry = datetime(2027, 2, 1, 0, 0, tzinfo=timezone.utc)
    with pytest.raises(ProfileVerificationError) as exc_info:
        verify_workstation_profile(signed, {"corp-k1": pub}, now=after_expiry)
    assert exc_info.value.reason_code == "profile_expired"


def test_profile_revision_downgrade_rejected() -> None:
    priv, pub = generate_ed25519_keypair()
    profile = _make_sample_profile(pub, revision=4)
    signed = sign_workstation_profile(profile, priv, key_id="corp-k1")

    with pytest.raises(ProfileVerificationError) as exc_info:
        verify_workstation_profile(
            signed,
            {"corp-k1": pub},
            min_revision=5,
            now=_NOW_VALID,
        )
    assert exc_info.value.reason_code == "profile_downgrade"


def test_profile_strict_origin_and_menu_validation() -> None:
    _, pub = generate_ed25519_keypair()

    # Non-HTTPS origin rejected by default
    with pytest.raises(ValidationError):
        ControlPlanePolicy(
            origin="http://control.example.com",
            endpoint_key=pub,
        )

    # Loopback HTTP allowed only with explicit opt-in
    dev_cp = ControlPlanePolicy(
        origin="http://127.0.0.1:8443",
        allow_loopback_dev=True,
        endpoint_key=pub,
    )
    assert dev_cp.origin == "http://127.0.0.1:8443"

    # Arbitrary shell string in menu items rejected
    with pytest.raises(ValidationError):
        BrandingPolicy(
            product_name="Runner",
            organization_name="Acme",
            allowed_menu_items=("status", "rm -rf /"),
        )

    # Extra unknown fields forbidden
    with pytest.raises(ValidationError):
        BrandingPolicy(
            product_name="Runner",
            organization_name="Acme",
            unexpected_field="nope",  # type: ignore[call-arg]
        )


def test_corporate_proxy_and_ca_bundle_validation() -> None:
    _, pub = generate_ed25519_keypair()

    # Explicit proxy requires URL
    with pytest.raises(ValidationError):
        ControlPlanePolicy(
            origin="https://control.acme.example",
            endpoint_key=pub,
            proxy_mode="explicit",
            explicit_proxy_url=None,
        )

    # Disabled proxy forbids explicit URL
    with pytest.raises(ValidationError):
        ControlPlanePolicy(
            origin="https://control.acme.example",
            endpoint_key=pub,
            proxy_mode="disabled",
            explicit_proxy_url="https://proxy.acme.example:8443",
        )

    # CA bundle rejects path traversal
    with pytest.raises(ValidationError):
        ControlPlanePolicy(
            origin="https://control.acme.example",
            endpoint_key=pub,
            ca_bundle_path="/etc/ssl/../shadow",
        )

    # Valid explicit corporate proxy + custom CA bundle
    valid_cp = ControlPlanePolicy(
        origin="https://control.acme.example",
        endpoint_key=pub,
        proxy_mode="explicit",
        explicit_proxy_url="https://proxy.corp.acme.example:8443",
        ca_bundle_path="/etc/ssl/certs/corp-tls-inspect.pem",
    )
    assert valid_cp.proxy_mode == "explicit"
    assert valid_cp.ca_bundle_path == "/etc/ssl/certs/corp-tls-inspect.pem"


def test_permission_intersection_prevents_escalation_and_enforces_runner_invariants() -> (
    None
):
    all_true = CapabilityFlags(
        recording=True,
        global_hotkeys=True,
        ui_automation=True,
        clipboard_access=True,
        file_system_write=True,
        network_egress=True,
        local_control_channel=True,
        auto_update=True,
        diagnostics_export=True,
    )
    admin_narrow = all_true.model_copy(
        update={"clipboard_access": False, "file_system_write": False}
    )

    # In WORKSTATION_RUNNER mode, recording & global_hotkeys are forced False even if every layer is True
    runner_eff = intersect_effective_policy(
        mode=WorkstationMode.WORKSTATION_RUNNER,
        build_capabilities=all_true,
        admin_policy=admin_narrow,
        signed_profile=all_true,
        server_grant=all_true,
    )
    assert runner_eff.recording is False
    assert runner_eff.global_hotkeys is False
    assert runner_eff.clipboard_access is False
    assert runner_eff.file_system_write is False
    assert runner_eff.ui_automation is True

    # In HEADLESS_DAEMON mode, recording & global_hotkeys are also forced False
    daemon_eff = intersect_effective_policy(
        mode=WorkstationMode.HEADLESS_DAEMON,
        build_capabilities=all_true,
        admin_policy=all_true,
        signed_profile=all_true,
        server_grant=all_true,
    )
    assert daemon_eff.recording is False
    assert daemon_eff.global_hotkeys is False

    # In ATTENDED_COPILOT mode, recording & global_hotkeys follow strict intersection
    copilot_eff = intersect_effective_policy(
        mode=WorkstationMode.ATTENDED_COPILOT,
        build_capabilities=all_true,
        admin_policy=all_true.model_copy(update={"recording": False}),
        signed_profile=all_true,
        server_grant=all_true,
    )
    assert copilot_eff.recording is False
    assert copilot_eff.global_hotkeys is True


def test_reference_profiles_are_valid_and_signable() -> None:
    priv, pub = generate_ed25519_keypair()
    ap = reference_accounts_payable_profile(pub)
    reg = reference_regulated_runner_profile(pub)

    for profile in (ap, reg):
        signed = sign_workstation_profile(profile, priv, key_id="ref")
        verified = verify_workstation_profile(signed, {"ref": pub}, now=_NOW_VALID)
        assert verified.profile_id == profile.profile_id


# ---------------------------------------------------------------------------
# 2. Staged TUF-Style Update Admission
# ---------------------------------------------------------------------------


def _build_signed_update(
    tmp_path: Path,
    *,
    version: str = "1.2.0",
    channel: str = "stable",
    filename: str = "openadapt-workstation-1.2.0.tar.gz",
    content: bytes = b"signed-release-binary-payload",
) -> tuple[UpdateAdmissionPolicy, object, Path, object]:
    priv, pub = generate_ed25519_keypair()
    artifact = tmp_path / "openadapt-workstation-1.2.0.tar.gz"
    artifact.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()

    payload = UpdateManifestPayload(
        version=version,
        channel=channel,  # type: ignore[arg-type]
        published_at="2026-05-01T00:00:00Z",
        expires_at="2026-12-01T00:00:00Z",
        artifact_filename=filename,
        artifact_sha256=digest,
        artifact_size_bytes=len(content),
    )
    manifest = sign_update_manifest(payload, priv, key_id="rel-1")
    admission = UpdateAdmissionPolicy(
        policy=UpdatePolicy(channel="stable", pinned_signer_keys=(pub,)),
        current_version="1.1.0",
        trusted_signer_keys={"rel-1": pub},
        staging_root=tmp_path,
    )
    return admission, manifest, artifact, priv


def test_update_admission_accepts_valid_manifest_when_idle(tmp_path: Path) -> None:
    admission, manifest, artifact, _ = _build_signed_update(tmp_path)
    decision = admission.admit(
        manifest,  # type: ignore[arg-type]
        runtime_state="idle",
        artifact_path=artifact,
        now=_NOW_VALID,
    )
    assert decision.admitted is True
    assert decision.reason_code == "admitted"


@pytest.mark.parametrize("blocked_state", sorted(UPDATE_BLOCKED_STATES))
def test_update_admission_blocked_during_active_or_reconciliation_states(
    tmp_path: Path,
    blocked_state: str,
) -> None:
    admission, manifest, artifact, _ = _build_signed_update(tmp_path)
    decision = admission.admit(
        manifest,  # type: ignore[arg-type]
        runtime_state=blocked_state,
        artifact_path=artifact,
        now=_NOW_VALID,
    )
    assert decision.admitted is False
    assert decision.reason_code == "runtime_state_blocked"


def test_update_admission_rejects_downgrade_and_channel_mismatch(
    tmp_path: Path,
) -> None:
    admission, manifest, artifact, _ = _build_signed_update(tmp_path, version="1.0.9")
    downgrade_decision = admission.admit(
        manifest,  # type: ignore[arg-type]
        runtime_state="idle",
        artifact_path=artifact,
        now=_NOW_VALID,
    )
    assert downgrade_decision.admitted is False
    assert downgrade_decision.reason_code == "version_downgrade"

    admission_ch, manifest_ch, artifact_ch, _ = _build_signed_update(
        tmp_path, channel="canary"
    )
    ch_decision = admission_ch.admit(
        manifest_ch,  # type: ignore[arg-type]
        runtime_state="idle",
        artifact_path=artifact_ch,
        now=_NOW_VALID,
    )
    assert ch_decision.admitted is False
    assert ch_decision.reason_code == "channel_mismatch"


def test_update_admission_rejects_bad_signature_traversal_and_symlink(
    tmp_path: Path,
) -> None:
    admission, manifest, artifact, _ = _build_signed_update(tmp_path)
    other_priv, _ = generate_ed25519_keypair()
    bad_sig_manifest = sign_update_manifest(
        manifest.payload,  # type: ignore[attr-defined]
        other_priv,
        key_id="rel-1",
    )
    sig_decision = admission.admit(
        bad_sig_manifest,
        runtime_state="idle",
        artifact_path=artifact,
        now=_NOW_VALID,
    )
    assert sig_decision.admitted is False
    assert sig_decision.reason_code == "invalid_signature"

    # Path traversal in artifact_filename
    admission_trav, manifest_trav, _, _ = _build_signed_update(
        tmp_path, filename="../escape.tar.gz"
    )
    trav_decision = admission_trav.admit(
        manifest_trav,  # type: ignore[arg-type]
        runtime_state="idle",
        now=_NOW_VALID,
    )
    assert trav_decision.admitted is False
    assert trav_decision.reason_code == "unsafe_artifact_path"

    # Symlink artifact rejected
    link_path = tmp_path / "symlink-artifact.tar.gz"
    link_path.symlink_to(artifact)
    sym_decision = admission.admit(
        manifest,  # type: ignore[arg-type]
        runtime_state="idle",
        artifact_path=link_path,
        now=_NOW_VALID,
    )
    assert sym_decision.admitted is False
    assert sym_decision.reason_code == "symlink_rejected"


# ---------------------------------------------------------------------------
# 3. WorkstationGuard: Pre-action safety invariants
# ---------------------------------------------------------------------------


def test_guard_blocks_locked_screen_and_probe_errors() -> None:
    locked = True
    guard = WorkstationGuard(
        GuardPolicy(require_unlocked_screen=True),
        screen_lock_probe=lambda: locked,
    )
    decision = guard.check_pre_action()
    assert decision.allowed is False
    assert decision.reason_code == "screen_locked"

    locked = False
    assert guard.check_pre_action().allowed is True

    # Probe failure fails closed
    def failing_probe() -> bool:
        raise RuntimeError("os probe unavailable")

    fail_guard = WorkstationGuard(
        GuardPolicy(require_unlocked_screen=True),
        screen_lock_probe=failing_probe,
    )
    fail_decision = fail_guard.check_pre_action()
    assert fail_decision.allowed is False
    assert fail_decision.reason_code == "screen_lock_probe_error"


def test_guard_clock_jump_latches_hold_until_explicit_resume() -> None:
    wall = [1_700_000_000.0]
    mono = [100.0]
    guard = WorkstationGuard(
        GuardPolicy(max_clock_jump_seconds=30.0),
        screen_lock_probe=lambda: False,
        wall_clock=lambda: wall[0],
        monotonic_clock=lambda: mono[0],
    )
    assert guard.check_pre_action().allowed is True

    # Simulate system sleep: wall clock advances 120s while monotonic advances 1s
    wall[0] += 120.0
    mono[0] += 1.0
    jumped = guard.check_pre_action()
    assert jumped.allowed is False
    assert jumped.reason_code == "clock_jump_hold"

    # Remains latched even if clocks stabilize
    wall[0] += 1.0
    mono[0] += 1.0
    still_held = guard.check_pre_action()
    assert still_held.allowed is False
    assert still_held.reason_code == "clock_jump_hold"

    # Explicit human resume clears hold
    guard.resume()
    assert guard.check_pre_action().allowed is True


def test_guard_human_takeover_latches_until_resume() -> None:
    guard = WorkstationGuard(
        GuardPolicy(pause_on_human_takeover=True),
        screen_lock_probe=lambda: False,
    )
    assert guard.check_pre_action().allowed is True

    guard.mark_human_takeover()
    decision = guard.check_pre_action()
    assert decision.allowed is False
    assert decision.reason_code == "human_takeover_hold"
    assert "human_takeover_hold" in guard.active_holds()

    guard.resume()
    assert guard.check_pre_action().allowed is True


def test_guard_origin_and_path_traversal_blocked() -> None:
    guard = WorkstationGuard(
        GuardPolicy(allowed_path_prefixes=("/ap/invoices",)),
        allowed_origins=("https://erp.acme.example",),
        screen_lock_probe=lambda: False,
    )

    ok = guard.check_pre_action(
        target_origin="https://erp.acme.example",
        target_path="/ap/invoices/2026/001",
    )
    assert ok.allowed is True

    bad_origin = guard.check_pre_action(
        target_origin="https://evil.example",
        target_path="/ap/invoices/2026/001",
    )
    assert bad_origin.allowed is False
    assert bad_origin.reason_code == "origin_not_allowed"

    bad_scheme = guard.check_pre_action(
        target_origin="javascript:alert(1)",
        target_path="/ap/invoices/2026/001",
    )
    assert bad_scheme.allowed is False
    assert bad_scheme.reason_code == "invalid_origin"

    for traversal in (
        "/ap/invoices/../../etc/passwd",
        "/ap/invoices/%2e%2e/secrets",
        "/ap/invoices/file\x00.pdf",
    ):
        trav_decision = guard.check_pre_action(
            target_origin="https://erp.acme.example",
            target_path=traversal,
        )
        assert trav_decision.allowed is False
        assert trav_decision.reason_code == "path_traversal_rejected"


def test_guard_voice_copilot_microphone_policy() -> None:
    # Default pause_on_microphone=False allows voice copilot when mic is active
    copilot_guard = WorkstationGuard(
        GuardPolicy(pause_on_microphone=False),
        screen_lock_probe=lambda: False,
        microphone_active_probe=lambda: True,
    )
    assert copilot_guard.check_pre_action().allowed is True

    # pause_on_microphone=True pauses when mic is active
    strict_guard = WorkstationGuard(
        GuardPolicy(pause_on_microphone=True),
        screen_lock_probe=lambda: False,
        microphone_active_probe=lambda: True,
    )
    decision = strict_guard.check_pre_action()
    assert decision.allowed is False
    assert decision.reason_code == "microphone_active"


def test_guard_unresolved_reconciliation_blocks_mutations() -> None:
    guard = WorkstationGuard(
        GuardPolicy(block_on_unresolved_reconciliation=True),
        screen_lock_probe=lambda: False,
    )
    guard.mark_unresolved_reconciliation(True)

    blocked = guard.check_pre_action(action_kind="mutation")
    assert blocked.allowed is False
    assert blocked.reason_code == "unresolved_reconciliation"

    # Read-only inspection remains permitted during reconciliation
    readonly = guard.check_pre_action(action_kind="read_only")
    assert readonly.allowed is True

    guard.mark_unresolved_reconciliation(False)
    assert guard.check_pre_action(action_kind="mutation").allowed is True


def test_guard_work_window_schedule() -> None:
    # Monday at 10:00 -> allowed; Sunday at 10:00 -> blocked; Monday at 22:00 -> blocked
    current_dt = [datetime(2026, 6, 1, 10, 0)]  # 2026-06-01 is Monday (weekday=0)
    guard = WorkstationGuard(
        GuardPolicy(
            work_window_days=(0, 1, 2, 3, 4),
            work_window_start_hour=8,
            work_window_end_hour=18,
        ),
        screen_lock_probe=lambda: False,
        local_datetime_fn=lambda: current_dt[0],
    )
    assert guard.check_pre_action().allowed is True

    current_dt[0] = datetime(2026, 6, 1, 22, 0)
    after_hours = guard.check_pre_action()
    assert after_hours.allowed is False
    assert after_hours.reason_code == "outside_work_window"

    current_dt[0] = datetime(2026, 5, 31, 10, 0)  # Sunday (weekday=6)
    weekend = guard.check_pre_action()
    assert weekend.allowed is False
    assert weekend.reason_code == "outside_work_window"


def test_guard_missing_probes_and_non_bool_mic_fail_closed() -> None:
    # require_unlocked_screen=True without screen_lock_probe fails closed
    no_screen_probe = WorkstationGuard(GuardPolicy(require_unlocked_screen=True))
    screen_dec = no_screen_probe.check_pre_action()
    assert screen_dec.allowed is False
    assert screen_dec.reason_code == "screen_lock_probe_missing"

    # pause_on_microphone=True without microphone_active_probe fails closed
    no_mic_probe = WorkstationGuard(
        GuardPolicy(pause_on_microphone=True),
        screen_lock_probe=lambda: False,
    )
    mic_missing = no_mic_probe.check_pre_action()
    assert mic_missing.allowed is False
    assert mic_missing.reason_code == "microphone_probe_missing"

    # Non-boolean microphone probe return fails closed
    bad_mic_probe = WorkstationGuard(
        GuardPolicy(pause_on_microphone=True),
        screen_lock_probe=lambda: False,
        microphone_active_probe=lambda: "yes",  # type: ignore[arg-type,return-value]
    )
    mic_invalid = bad_mic_probe.check_pre_action()
    assert mic_invalid.allowed is False
    assert mic_invalid.reason_code == "microphone_probe_invalid"


def test_guard_path_required_and_empty_origin_allowlist_fail_closed() -> None:
    # allowed_path_prefixes configured with target_path=None -> path_required
    path_guard = WorkstationGuard(
        GuardPolicy(allowed_path_prefixes=("/ap/invoices",)),
        screen_lock_probe=lambda: False,
    )
    missing_path = path_guard.check_pre_action(target_path=None)
    assert missing_path.allowed is False
    assert missing_path.reason_code == "path_required"

    # Empty allowed_origins with supplied target_origin -> origin_not_allowed
    origin_guard = WorkstationGuard(
        GuardPolicy(),
        allowed_origins=(),
        screen_lock_probe=lambda: False,
    )
    supplied_origin = origin_guard.check_pre_action(
        target_origin="https://erp.acme.example"
    )
    assert supplied_origin.allowed is False
    assert supplied_origin.reason_code == "origin_not_allowed"


@pytest.mark.parametrize(
    "bypass_path",
    [
        "/ap/invoices/%252e%252e/secrets",
        "/ap/invoices/%2525252525252e%2525252525252e/secrets",
        "/ap/invoices/..;/secrets",
        "/ap/invoices/..?a=1",
        "/ap/invoices/..#a",
        "/ap/invoices/%2e%2e%3b/secrets",
        "/ap/invoices/%25",
        "/ap/invoices/sub\\..\\secrets",
    ],
)
def test_guard_blocks_encoded_and_delimiter_path_bypasses(bypass_path: str) -> None:
    guard = WorkstationGuard(
        GuardPolicy(allowed_path_prefixes=("/ap/invoices",)),
        allowed_origins=("https://erp.acme.example",),
        screen_lock_probe=lambda: False,
    )
    decision = guard.check_pre_action(
        target_origin="https://erp.acme.example",
        target_path=bypass_path,
    )
    assert decision.allowed is False
    assert decision.reason_code == "path_traversal_rejected"


@pytest.mark.parametrize(
    "malformed_origin",
    [
        "https://erp.acme.example:99999",
        "https://erp.acme.example:abc",
        "https://[::1",
        ":99999",
        ":abc",
        "[::1",
    ],
)
def test_guard_malformed_origin_returns_structured_denial(
    malformed_origin: str,
) -> None:
    guard = WorkstationGuard(
        GuardPolicy(),
        allowed_origins=("https://erp.acme.example",),
        screen_lock_probe=lambda: False,
    )
    decision = guard.check_pre_action(target_origin=malformed_origin)
    assert decision.allowed is False
    assert decision.reason_code == "invalid_origin"


def test_guard_origin_default_port_normalization_and_ipv6_brackets() -> None:
    guard = WorkstationGuard(
        GuardPolicy(),
        allowed_origins=(
            "https://erp.acme.example:443",
            "http://127.0.0.1:80",
            "https://[::1]:443",
            "https://[::1]:8443",
        ),
        screen_lock_probe=lambda: False,
    )
    assert guard.check_pre_action(target_origin="https://erp.acme.example").allowed
    assert guard.check_pre_action(target_origin="https://erp.acme.example:443").allowed
    assert guard.check_pre_action(target_origin="http://127.0.0.1").allowed
    assert guard.check_pre_action(target_origin="https://[::1]").allowed
    assert guard.check_pre_action(target_origin="https://[::1]:8443").allowed
    assert (
        guard.check_pre_action(target_origin="https://[::1]:9443").reason_code
        == "origin_not_allowed"
    )


def test_guard_app_and_window_title_allowlist_enforcement() -> None:
    guard = WorkstationGuard(
        GuardPolicy(
            allowed_apps=("LedgerFlow Desktop",),
            allowed_window_titles=("* - LedgerFlow ERP",),
        ),
        screen_lock_probe=lambda: False,
    )

    missing_app = guard.check_pre_action(
        target_window_title="Invoices - LedgerFlow ERP"
    )
    assert missing_app.allowed is False
    assert missing_app.reason_code == "app_required"

    wrong_app = guard.check_pre_action(
        target_app="Terminal",
        target_window_title="Invoices - LedgerFlow ERP",
    )
    assert wrong_app.allowed is False
    assert wrong_app.reason_code == "app_not_allowed"

    missing_title = guard.check_pre_action(target_app="LedgerFlow Desktop")
    assert missing_title.allowed is False
    assert missing_title.reason_code == "window_title_required"

    wrong_title = guard.check_pre_action(
        target_app="LedgerFlow Desktop",
        target_window_title="System Settings",
    )
    assert wrong_title.allowed is False
    assert wrong_title.reason_code == "window_title_not_allowed"

    allowed = guard.check_pre_action(
        target_app="ledgerflow desktop",
        target_window_title="Invoices - LedgerFlow ERP",
    )
    assert allowed.allowed is True


@pytest.mark.parametrize(
    "disallowed_state",
    [
        "reconciliation_required",
        "needs_reconciliation",
        "running",
        "WRITING",
        "IDLE",
        "paused",
        "",
        "unknown_state",
    ],
)
def test_update_admission_positive_state_allowlist_and_holds(
    tmp_path: Path,
    disallowed_state: str,
) -> None:
    admission, manifest, artifact, _ = _build_signed_update(tmp_path)
    rejected = admission.admit(
        manifest,  # type: ignore[arg-type]
        runtime_state=disallowed_state,
        artifact_path=artifact,
        now=_NOW_VALID,
    )
    assert rejected.admitted is False
    assert rejected.reason_code == "runtime_state_blocked"

    # Stopped is positively allowed when unresolved_holds_count == 0
    stopped_ok = admission.admit(
        manifest,  # type: ignore[arg-type]
        runtime_state="stopped",
        unresolved_holds_count=0,
        artifact_path=artifact,
        now=_NOW_VALID,
    )
    assert stopped_ok.admitted is True

    # Non-zero unresolved_holds_count blocks even in idle state
    held = admission.admit(
        manifest,  # type: ignore[arg-type]
        runtime_state="idle",
        unresolved_holds_count=1,
        artifact_path=artifact,
        now=_NOW_VALID,
    )
    assert held.admitted is False
    assert held.reason_code == "unresolved_holds_blocked"


def test_update_admission_enforces_pinned_signers_future_published_at_and_filename(
    tmp_path: Path,
) -> None:
    pinned_priv, pinned_pub = generate_ed25519_keypair()
    unpinned_priv, unpinned_pub = generate_ed25519_keypair()
    content = b"signed-release-binary-payload"
    artifact = tmp_path / "openadapt-workstation-1.2.0.tar.gz"
    artifact.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()

    payload = UpdateManifestPayload(
        version="1.2.0",
        channel="stable",
        published_at="2026-05-01T00:00:00Z",
        expires_at="2026-12-01T00:00:00Z",
        artifact_filename="openadapt-workstation-1.2.0.tar.gz",
        artifact_sha256=digest,
        artifact_size_bytes=len(content),
    )

    admission = UpdateAdmissionPolicy(
        policy=UpdatePolicy(channel="stable", pinned_signer_keys=(pinned_pub,)),
        current_version="1.1.0",
        trusted_signer_keys={"pinned": pinned_pub, "unpinned": unpinned_pub},
        staging_root=tmp_path,
    )

    # Signed by a trusted key that is NOT in pinned_signer_keys -> rejected
    unpinned_manifest = sign_update_manifest(payload, unpinned_priv, key_id="unpinned")
    unpinned_dec = admission.admit(
        unpinned_manifest,
        runtime_state="idle",
        artifact_path=artifact,
        now=_NOW_VALID,
    )
    assert unpinned_dec.admitted is False
    assert unpinned_dec.reason_code == "signer_not_pinned"

    # Future published_at beyond 60s skew tolerance -> rejected
    future_payload = payload.model_copy(
        update={
            "published_at": "2026-06-01T12:05:00Z",
            "expires_at": "2026-12-01T00:00:00Z",
        }
    )
    future_manifest = sign_update_manifest(future_payload, pinned_priv, key_id="pinned")
    future_dec = admission.admit(
        future_manifest,
        runtime_state="idle",
        artifact_path=artifact,
        now=_NOW_VALID,
    )
    assert future_dec.admitted is False
    assert future_dec.reason_code == "manifest_not_yet_valid"

    # Staged artifact filename mismatch -> rejected
    wrong_name = tmp_path / "different-name.tar.gz"
    wrong_name.write_bytes(content)
    pinned_manifest = sign_update_manifest(payload, pinned_priv, key_id="pinned")
    mismatch_dec = admission.admit(
        pinned_manifest,
        runtime_state="idle",
        artifact_path=wrong_name,
        now=_NOW_VALID,
    )
    assert mismatch_dec.admitted is False
    assert mismatch_dec.reason_code == "artifact_filename_mismatch"


# ---------------------------------------------------------------------------
# 4. Authenticated Local Control Channel (AF_UNIX + HMAC-SHA256)
# ---------------------------------------------------------------------------


def test_local_control_roundtrip_and_socket_permissions() -> None:
    key = secrets.token_bytes(32)
    runtime = WorkstationControlRuntime(
        mode="workstation_runner",
        profile_id="accounts-payable-runner",
        profile_revision=7,
    )
    with tempfile.TemporaryDirectory(prefix="oa_ctl_") as tmpdir:
        sock_dir = Path(tmpdir) / "run"
        sock_path = sock_dir / "ctl.sock"

        with LocalControlServer(sock_path, key, runtime):
            dir_mode = stat.S_IMODE(os.stat(sock_dir).st_mode)
            sock_mode = stat.S_IMODE(os.stat(sock_path).st_mode)
            assert dir_mode == 0o700
            assert sock_mode == 0o600

            client = LocalControlClient(sock_path, key)
            st = client.status()
            assert st["ok"] is True
            assert st["data"]["state"] == "idle"

            paused = client.pause()
            assert paused["ok"] is True
            assert paused["data"]["state"] == "paused"

            resumed = client.resume()
            assert resumed["ok"] is True
            assert resumed["data"]["state"] == "idle"
            assert resumed["data"]["resumed"] is True

            diag = client.diagnostics()
            assert diag["ok"] is True
            assert set(diag["data"].keys()) == DIAGNOSTIC_ALLOWLIST_KEYS
            assert diag["data"]["profile_id"] == "accounts-payable-runner"
            assert diag["data"]["profile_revision"] == 7


def test_local_control_rejects_wrong_hmac_and_unknown_command() -> None:
    server_key = secrets.token_bytes(32)
    wrong_key = secrets.token_bytes(32)
    runtime = WorkstationControlRuntime()

    with tempfile.TemporaryDirectory(prefix="oa_ctl_") as tmpdir:
        sock_path = Path(tmpdir) / "ctl.sock"
        with LocalControlServer(sock_path, server_key, runtime):
            bad_client = LocalControlClient(sock_path, wrong_key)
            unauth = bad_client.status()
            assert unauth["ok"] is False
            assert unauth["error_code"] == "unauthorized"

            good_client = LocalControlClient(sock_path, server_key)
            unknown = good_client.send_command("exec_shell", {"cmd": "id"})
            assert unknown["ok"] is False
            assert unknown["error_code"] == "unknown_command"


def test_local_control_panic_stop_marks_inflight_reconciliation_required() -> None:
    key = secrets.token_bytes(32)
    abort_called = threading.Event()
    runtime = WorkstationControlRuntime(
        mode="workstation_runner",
        profile_id="accounts-payable-runner",
        profile_revision=3,
        on_panic_stop=abort_called.set,
    )
    runtime.begin_mutation("op-invoice-post-42")

    with tempfile.TemporaryDirectory(prefix="oa_ctl_") as tmpdir:
        sock_path = Path(tmpdir) / "ctl.sock"
        with LocalControlServer(sock_path, key, runtime):
            client = LocalControlClient(sock_path, key)
            panic = client.panic_stop()
            assert panic["ok"] is True
            assert panic["data"]["panic_latched"] is True
            assert panic["data"]["state"] == "reconciliation_required"
            assert panic["data"]["reconciliation_required_ops"] == [
                "op-invoice-post-42"
            ]
            assert abort_called.is_set()
            assert (
                runtime.mutation_status("op-invoice-post-42")
                == "reconciliation_required"
            )

            # Resume refuses to proceed while reconciliation is unresolved
            resume_resp = client.resume()
            assert resume_resp["ok"] is True
            assert resume_resp["data"]["resumed"] is False
            assert resume_resp["data"]["reason_code"] == "reconciliation_required"

            diag = client.diagnostics()
            assert diag["data"]["unresolved_holds_count"] == 1
            assert diag["data"]["last_error_code"] == "panic_stop"


def test_local_control_rejects_oversized_unix_socket_path() -> None:
    too_long = Path("/tmp/" + "a" * 110 + "/ctl.sock")
    with pytest.raises(ValueError, match="103 bytes"):
        validate_unix_socket_path(too_long)


# ---------------------------------------------------------------------------
# 5. Zero-vertical-leakage check across all 3 enterprise workstation modules
# ---------------------------------------------------------------------------


def test_zero_vertical_leakage_in_workstation_modules() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    module_paths = [
        repo_root / "openadapt" / "workstation_profile.py",
        repo_root / "openadapt" / "workstation_guard.py",
        repo_root / "openadapt" / "workstation_control.py",
    ]
    forbidden_terms = (
        "empowerai",
        "clearfills",
        "clinical",
        "patient",
        "ehr",
        "emr",
        "hipaa",
        "phi",
        "pharmacy",
        "prescription",
        "rx",
        "epic",
        "cerner",
        "meditech",
        "oscar",
    )
    for path in module_paths:
        content = path.read_text(encoding="utf-8").lower()
        for term in forbidden_terms:
            pattern = rf"(?<![a-z]){re.escape(term)}(?![a-z])"
            assert re.search(pattern, content) is None, (
                f"forbidden vertical term {term!r} found in {path.name}"
            )
