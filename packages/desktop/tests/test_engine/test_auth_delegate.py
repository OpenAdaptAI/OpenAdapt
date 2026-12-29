"""End-to-end tests for inline auth_delegate workflow continuity and Vault runner."""

from __future__ import annotations

from pathlib import Path

from openadapt_desktop.auth_delegate import (
    AuthDelegateRunner,
    AuthRunContext,
    probe_vault_provider,
)
from openadapt_desktop.semantic_discovery import SemanticDiscoveryService
from openadapt_desktop.sensitivity_gate import build_auth_delegate_step


def test_inline_auth_delegate_preserved_in_mined_workflow_and_burst_collapsed(
    tmp_path: Path,
) -> None:
    now = [1000.0]
    svc = SemanticDiscoveryService(tmp_path, clock=lambda: now[0])
    svc.set_policy(
        tier="L2_local_semantic",
        allowlist_apps=["ConnectWise", "msedge"],
        allowed_origins=["portal.acme.example"],
        vault_auth_provider="1password",
        min_repeats=2,
    )

    for run_idx in range(2):
        now[0] += 60.0 * (run_idx + 1)
        # Pre-login step
        svc.observe_event(
            app_owner="msedge",
            action_kind="navigate",
            browser_origin="https://portal.acme.example/login",
            browser_profile="Work",
            control_id="nav_portal",
            client_id="acme",
        )
        # Login burst (2 rapid password events within 30s -> collapsed into ONE inline step)
        r1 = svc.observe_event(
            app_owner="msedge",
            action_kind="type_commit",
            browser_origin="https://portal.acme.example/login",
            browser_profile="Work",
            is_password_field=True,
            field_value="SuperSecret#99",
            client_id="acme",
        )
        now[0] += 2.0
        r2 = svc.observe_event(
            app_owner="msedge",
            action_kind="click",
            browser_origin="https://portal.acme.example/login",
            browser_profile="Work",
            window_title="Sign in - Acme",
            client_id="acme",
        )
        assert r1["event"]["kind"] == "auth_delegate_suggested"
        assert r2.get("deduplicated") is True
        # Post-login work step
        svc.observe_event(
            app_owner="msedge",
            action_kind="click",
            browser_origin="https://portal.acme.example/tickets",
            browser_profile="Work",
            control_id="btn_open_queue",
            client_id="acme",
        )

    mined = svc.mine_repeated_workflows(min_repeats=2, client_id="acme")
    assert mined["ok"] is True
    auth_proposals = [p for p in mined["proposals"] if p.get("includes_auth_delegate")]
    assert len(auth_proposals) >= 1
    structured = auth_proposals[0]["structured_steps"]
    auth_steps = [s for s in structured if s.get("kind") == "auth_delegate"]
    assert len(auth_steps) == 1
    assert auth_steps[0]["provider"] == "1password"
    assert auth_steps[0]["target_origin_or_host"] == "portal.acme.example"
    assert auth_steps[0]["stores_secret"] is False
    assert auth_steps[0].get("expected_post_auth_screen_id")

    raw_disk = (tmp_path / "discovery" / "events.jsonl").read_text(encoding="utf-8")
    assert "SuperSecret#99" not in raw_disk


def test_auth_delegate_runner_modes_and_lockout_and_zeroing() -> None:
    step = build_auth_delegate_step(
        client_id="acme",
        origin_or_host="https://portal.acme.example/login",
        provider="1password",
        method="auto",
        vault_item_ref="op://ClientAcme/Portal",
        expected_account="acme-bot@acme.example",
        expected_post_auth_screen_id="screen_app_queue",
    )["step"]

    # 1. Already signed in -> skips sign-in immediately.
    runner = AuthDelegateRunner()
    r_skip = runner.execute(
        step,
        AuthRunContext(
            active_client_id="acme",
            active_origin_or_host="portal.acme.example",
            already_signed_in=True,
        ),
    )
    assert r_skip["ok"] is True and r_skip["status"] == "already_signed_in"

    # 2. Wrong client or wrong origin -> refuses before touching vault.
    r_wrong_client = runner.execute(
        step,
        AuthRunContext(active_client_id="client-b", active_origin_or_host="portal.acme.example"),
    )
    assert r_wrong_client["ok"] is False and r_wrong_client["reason"] == "client_tenant_mismatch"

    # 3. Vault CLI mode zeroes bytearray in memory even on success, and resumes after MFA.
    leaked_buf = bytearray(b"CanaryPassword!42")
    injected_seen: list[bytes] = []
    mfa_calls: list[tuple[str, str]] = []
    vault_runner = AuthDelegateRunner(
        read_vault_secret_fn=lambda prov, ref: leaked_buf,
        inject_secret_fn=lambda b: (injected_seen.append(bytes(b)) or True),
        wait_mfa_fn=lambda c, t: (mfa_calls.append((c, t)) or True),
        verify_signed_in_fn=lambda c, scr: scr == "screen_app_queue",
    )
    r_ok = vault_runner.execute(
        step,
        AuthRunContext(
            active_client_id="acme",
            active_origin_or_host="portal.acme.example",
            mfa_challenge_present=True,
            observed_account="acme-bot@acme.example",
        ),
    )
    assert r_ok["ok"] is True and r_ok["resumed"] is True and r_ok["mfa_paused"] is True
    assert bytes(leaked_buf) == b"\x00" * len(leaked_buf)
    assert "CanaryPassword" not in str(r_ok)
    assert len(mfa_calls) == 1

    # 4. Single-attempt lockout guard stops after 1 failed attempt.
    fail_runner = AuthDelegateRunner(
        read_vault_secret_fn=lambda prov, ref: bytearray(b"WrongPass"),
        inject_secret_fn=lambda b: False,
    )
    r_fail = fail_runner.execute(
        step,
        AuthRunContext(active_client_id="acme", active_origin_or_host="portal.acme.example"),
    )
    assert r_fail["ok"] is False
    assert r_fail["reason"] == "single_attempt_failed_stop_to_avoid_lockout"


    # 5. Outside-VDI guest surface without verified binding refuses blind auto-inject.
    vdi_fail = AuthDelegateRunner(
        read_vault_secret_fn=lambda prov, ref: bytearray(b"Secret"),
        inject_secret_fn=lambda b: True,
    ).execute(
        step,
        AuthRunContext(
            active_client_id="acme",
            active_origin_or_host="portal.acme.example",
            is_vdi_guest_surface=True,
        ),
    )
    assert vdi_fail["ok"] is False
    assert vdi_fail["reason"] == "vdi_guest_requires_human_or_verified_binding"


def test_probe_vault_provider_read_only() -> None:
    assert probe_vault_provider("sso")["ready"] is True
    assert probe_vault_provider("1password")["ok"] is True
    assert probe_vault_provider("unknown_vault")["ok"] is False
