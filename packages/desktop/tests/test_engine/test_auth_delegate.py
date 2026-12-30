"""End-to-end tests for inline auth_delegate workflow continuity and Vault runner."""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any

import pytest

from openadapt_desktop import exception_queue
from openadapt_desktop.auth_delegate import (
    AuthDelegateRunner,
    AuthRunContext,
    open_sign_in_card,
    probe_vault_provider,
)
from openadapt_desktop.config import EngineConfig
from openadapt_desktop.dispatch import EngineDispatcher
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
            observed_account="ACME-bot@acme.example",
        ),
    )
    assert r_skip["verified"] is True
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
        inject_secret_fn=lambda b: injected_seen.append(bytes(b)) or True,
        wait_mfa_fn=lambda c, t: mfa_calls.append((c, t)) or True,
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
        verify_signed_in_fn=lambda c, scr: True,
        observe_account_fn=lambda: "acme-bot@acme.example",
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
    for provider in ("sso", "passkey"):
        got = probe_vault_provider(provider)
        assert got["status"] == "human_handoff_ready"
        assert "tested" not in str(got) and "configured" not in str(got)
    assert probe_vault_provider("1password")["ok"] is True
    assert probe_vault_provider("unknown_vault")["ok"] is False


# ----------------------------------------------------------- honest handoffs

HERE = {"active_client_id": "acme", "active_origin_or_host": "portal.acme.example"}
ACCOUNT = "bot@acme.example"


def _step(**kwargs: Any) -> dict[str, Any]:
    options = {"client_id": "acme", "origin_or_host": "portal.acme.example", **kwargs}
    return build_auth_delegate_step(**options)["step"]


@pytest.mark.parametrize("provider", ["sso", "passkey", "human_handoff", "1password", "wincred"])
def test_a_runner_without_functions_hands_over_to_the_person(provider) -> None:
    got = AuthDelegateRunner().execute(_step(provider=provider), AuthRunContext(**HERE))
    assert got["status"] == "awaiting_human_signin"
    assert got["ok"] is False and got["resumed"] is False and got["verified"] is False
    assert got["capture_suspended"] is True
    assert "Sign in" in got["instructions"] and "confirm" in got["instructions"]


def test_only_a_full_set_with_a_passing_check_resumes() -> None:
    """Every combination of the functions, for every method and state."""
    functions = {
        "trigger_autofill_fn": lambda _p, _h: True,
        "read_vault_secret_fn": lambda _p, _r: bytearray(b"x"),
        "inject_secret_fn": lambda _b: True,
        "wait_mfa_fn": lambda _c, _t: True,
        "verify_signed_in_fn": lambda _c, _s: True,
        "observe_account_fn": lambda: ACCOUNT,
    }
    resumed = 0
    for count in range(len(functions) + 1):
        for names in itertools.combinations(functions, count):
            runner = AuthDelegateRunner(**{n: functions[n] for n in names})
            for provider, account, mfa, vdi in itertools.product(
                ("sso", "1password", "wincred"), ("", ACCOUNT), (False, True), (False, True)
            ):
                got = runner.execute(
                    _step(provider=provider, expected_account=account),
                    AuthRunContext(**HERE, mfa_challenge_present=mfa, is_vdi_guest_surface=vdi),
                )
                if got.get("status") != "signed_in_and_resumed":
                    assert got["status"] == "awaiting_human_signin" and not got["resumed"]
                    continue
                resumed += 1
                assert got["verified"] is True and "verify_signed_in_fn" in names
                assert not account or "observe_account_fn" in names
                assert not (mfa or provider == "sso") or "wait_mfa_fn" in names
    assert resumed


def test_a_failing_check_never_resumes() -> None:
    runner = AuthDelegateRunner(
        wait_mfa_fn=lambda _c, _t: True, verify_signed_in_fn=lambda _c, _s: False
    )
    got = runner.execute(_step(), AuthRunContext(**HERE))
    assert got["reason"] == "signed_in_verification_failed" and got["resumed"] is False
    wrong = AuthDelegateRunner(
        wait_mfa_fn=lambda _c, _t: True,
        verify_signed_in_fn=lambda _c, _s: True,
        observe_account_fn=lambda: "someone.else@acme.example",
    )
    got = wrong.execute(_step(expected_account=ACCOUNT), AuthRunContext(**HERE))
    assert got["reason"] == "expected_account_mismatch" and got["resumed"] is False


def test_nothing_is_touched_when_one_function_is_missing() -> None:
    def read(_p: str, _r: str) -> bytearray:
        raise AssertionError("read a password it could not check")

    runner = AuthDelegateRunner(read_vault_secret_fn=read, inject_secret_fn=lambda _b: True)
    got = runner.execute(_step(provider="wincred"), AuthRunContext(**HERE))
    assert got["reason"] == "sign_in_check_not_connected"


@pytest.mark.parametrize(
    ("account", "observed", "reason"),
    [
        (ACCOUNT, "other@acme.example", "expected_account_mismatch"),
        (ACCOUNT, "", "expected_account_not_observed"),
        ("", "", "signed_in_state_not_verified"),
    ],
)
def test_already_signed_in_still_checks_the_account(account, observed, reason) -> None:
    got = AuthDelegateRunner().execute(
        _step(expected_account=account),
        AuthRunContext(**HERE, already_signed_in=True, observed_account=observed),
    )
    assert got["ok"] is False and got["resumed"] is False and got["reason"] == reason


@pytest.mark.parametrize("missing", ["active_client_id", "active_origin_or_host"])
def test_a_step_cant_vouch_for_where_it_runs(tmp_path, missing) -> None:
    here = {**HERE, missing: ""}
    got = AuthDelegateRunner().execute(_step(), AuthRunContext(**here))
    assert got["reason"] == "caller_context_missing"
    disp = EngineDispatcher(EngineConfig(data_dir=tmp_path))
    here.pop(missing)
    got = disp.dispatch("run_auth_delegate", {"step": _step(), **here})
    assert got["reason"] == "caller_context_missing" and got["resumed"] is False


@pytest.fixture
def exceptions(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path / "home"))
    return tmp_path / "home" / "exceptions"


def test_the_command_puts_a_card_in_the_stop_queue(tmp_path, exceptions) -> None:
    disp = EngineDispatcher(EngineConfig(data_dir=tmp_path / "data"))
    disp.services.db.initialize()
    step = _step(provider="passkey", expected_account=ACCOUNT)
    got = disp.dispatch("run_auth_delegate", {"step": step, **HERE})
    assert got["status"] == "awaiting_human_signin"
    again = disp.dispatch("run_auth_delegate", {"step": step, **HERE})
    assert again["stop_card"] == got["stop_card"]  # one card per sign-in

    (card,) = [c for c in disp._stop_cards() if c["kind"] == "exception"]
    assert card["source"]["id"] == got["stop_card"]["card_id"]
    assert card["summary"] == got["instructions"]
    assert {c["id"] for c in card["choices"]} == {"done_by_person", "skip", "abort", "leave"}
    text = json.dumps(card)
    assert "acme" not in text  # it can reach a paired phone


def test_a_code_prompt_gets_its_own_card(exceptions) -> None:
    got = AuthDelegateRunner(open_card_fn=open_sign_in_card).execute(
        _step(), AuthRunContext(**HERE, mfa_challenge_present=True)
    )
    assert got["mfa_paused"] is True
    (card,) = exception_queue.open_cards()
    assert card["kind"] == "second_factor"


def test_the_card_matches_flows_contract(exceptions) -> None:
    types = pytest.importorskip("openadapt_types.exception_card")
    AuthDelegateRunner(open_card_fn=open_sign_in_card).execute(_step(), AuthRunContext(**HERE))
    (raw,) = exception_queue.open_cards()
    card = types.ExceptionCardV1.model_validate(raw)
    assert card.wire() == raw


def test_a_card_that_cant_be_written_is_not_claimed(exceptions) -> None:
    exceptions.parent.mkdir(parents=True)
    exceptions.write_text("a file where the folder belongs")
    got = AuthDelegateRunner(open_card_fn=open_sign_in_card).execute(
        _step(), AuthRunContext(**HERE)
    )
    assert got["stop_card"] is None and got["status"] == "awaiting_human_signin"


def test_the_organization_limits_sign_in_providers(tmp_path, exceptions) -> None:
    (tmp_path / "org_scope_policy.json").write_text(
        json.dumps({"org.discovery_vault_auth_providers": ["sso"]})
    )
    disp = EngineDispatcher(EngineConfig(data_dir=tmp_path))
    refused = disp.dispatch("run_auth_delegate", {"step": _step(provider="1password"), **HERE})
    assert refused["reason"] == "provider_not_allowed_by_org"
    allowed = disp.dispatch("run_auth_delegate", {"step": _step(provider="sso"), **HERE})
    assert allowed["status"] == "awaiting_human_signin"


def test_an_account_is_kept_or_refused_never_dropped() -> None:
    """Dropping it would turn the account check off without a word."""
    for name in ("acme-bot@acme.example", "j.smith+ops@acme.example", "jsmith"):
        assert _step(expected_account=name)["expected_account"] == name
    for bad in ("CanaryPassword!42", "ACME\\jsmith", "Xk9#mQ2$vL7p", "123-45-6789"):
        built = build_auth_delegate_step(
            client_id="acme", origin_or_host="portal.acme.example", expected_account=bad
        )
        assert built["ok"] is False and bad not in str(built)
