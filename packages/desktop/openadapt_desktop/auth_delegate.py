"""Sign-in handoffs: OpenAdapt stops, a person signs in, the person confirms.

An ``auth_delegate`` step says which client and site a sign-in belongs to. It
never holds a password. Desktop has no part that signs in by itself today, so
running a step opens a card in the stop queue and returns
``awaiting_human_signin``. The person signs in with their password manager,
passkey or company sign-in, then answers the card.

:class:`AuthDelegateRunner` also accepts functions that sign in and check the
result, for a caller that has them. It uses them only when every one the step
needs is present, the last being the check that the right page and account are
open. With one missing it does nothing and hands over to the person.
``signed_in_and_resumed`` is returned only after that check passed.

A password a function reads is held in a ``bytearray``, zeroed right after
use, and tried once, so a wrong one can't lock the account.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from loguru import logger

from openadapt_desktop import child_process, exception_queue
from openadapt_desktop.context_scope import normalize_app_id, normalize_origin, sanitize_client_id
from openadapt_desktop.sensitivity_gate import VAULT_AUTH_PROVIDERS

AUTH_METHODS = ("auto", "autofill", "vault_cli", "sso", "passkey", "human_handoff")

_AUTOFILL_HOTKEYS: dict[str, tuple[str, str]] = {
    # (macOS hotkey, Windows/Linux hotkey)
    "1password": ("cmd+\\", "ctrl+\\"),
    "bitwarden": ("cmd+shift+l", "ctrl+shift+l"),
}


_HUMAN_MESSAGES = {
    "sso": (
        "OpenAdapt pauses so you can complete your company sign-in in the browser. "
        "There is nothing to test in advance."
    ),
    "passkey": (
        "OpenAdapt pauses so you can answer the passkey prompt. "
        "There is nothing to test in advance."
    ),
    "human_handoff": "OpenAdapt pauses so you can sign in yourself.",
}


def probe_vault_provider(provider: str) -> dict[str, Any]:
    """Read-only local readiness check for a sign-in provider (never accesses secrets)."""
    prov = str(provider or "sso").strip().lower()
    if prov not in VAULT_AUTH_PROVIDERS:
        return {
            "ok": False,
            "ready": False,
            "provider": prov,
            "error": f"Unknown provider: {prov}",
        }
    if prov in _HUMAN_MESSAGES:
        # Nothing on this computer can test these: a person completes them.
        return {
            "ok": True,
            "ready": True,
            "status": "human_handoff_ready",
            "status_label": "needs_human_sign_in",
            "provider": prov,
            "mode": "human_handoff",
            "message": _HUMAN_MESSAGES[prov],
        }
    if prov == "1password":
        op_path = shutil.which("op")
        if not op_path:
            return {
                "ok": True,
                "ready": True,
                "provider": prov,
                "mode": "autofill",
                "cli_installed": False,
                "status": "human_handoff_ready",
                "message": (
                    "OpenAdapt pauses so you can sign in with 1Password. "
                    "The 1Password command line tool isn't installed."
                ),
            }
        try:
            proc = child_process.run(
                [op_path, "whoami"], capture_output=True, text=True, timeout=3, check=False
            )
            signed_in = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            signed_in = False
        return {
            "ok": True,
            "ready": True,
            "status": "human_handoff_ready",
            "provider": prov,
            "mode": "autofill",
            "cli_installed": True,
            "cli_signed_in": signed_in,
            "message": (
                "OpenAdapt pauses so you can sign in with 1Password. Its command line tool is "
                + ("signed in." if signed_in else "installed but not signed in.")
            ),
        }
    if prov == "bitwarden":
        bw_path = shutil.which("bw")
        return {
            "ok": True,
            "ready": True,
            "provider": prov,
            "status": "human_handoff_ready",
            "mode": "autofill",
            "cli_installed": bool(bw_path),
            "message": (
                "OpenAdapt pauses so you can sign in with Bitwarden. Its command line tool "
                + ("is installed." if bw_path else "isn't installed.")
            ),
        }
    if prov == "wincred":
        is_win = sys.platform == "win32"
        return {
            "ok": True,
            "ready": is_win,
            "provider": prov,
            "status": "human_handoff_ready" if is_win else "unsupported_os",
            "mode": "vault_cli" if is_win else "unsupported_os",
            "message": (
                "Windows Credential Manager is on this computer. OpenAdapt pauses so you "
                "can sign in with it."
                if is_win
                else "Windows Credential Manager is only available on Windows."
            ),
        }
    if prov == "keychain":
        is_mac = sys.platform == "darwin" and bool(shutil.which("security"))
        return {
            "ok": True,
            "ready": is_mac,
            "provider": prov,
            "status": "human_handoff_ready" if is_mac else "unsupported_os",
            "mode": "vault_cli" if is_mac else "unsupported_os",
            "message": (
                "macOS Keychain is on this computer. OpenAdapt pauses so you can sign in with it."
                if is_mac
                else "macOS Keychain is only available on macOS."
            ),
        }
    return {"ok": True, "ready": False, "provider": prov, "message": "Provider not ready."}


def _zero_bytearray(buf: bytearray) -> None:
    for i in range(len(buf)):
        buf[i] = 0


@dataclass(frozen=True)
class AuthRunContext:
    """What the caller sees on the screen now, passed to :meth:`execute`."""

    active_client_id: str
    active_origin_or_host: str
    already_signed_in: bool = False
    mfa_challenge_present: bool = False
    is_vdi_guest_surface: bool = False
    post_login_screen_id: str = ""
    observed_account: str = ""


_PROVIDER_WORDS = {
    "1password": "1Password",
    "bitwarden": "Bitwarden",
    "wincred": "Windows Credential Manager",
    "keychain": "macOS Keychain",
    "passkey": "your passkey",
    "sso": "your company sign-in",
}


def sign_in_instructions(provider: str, *, second_factor: bool = False) -> str:
    """What the person should do. Fixed words: no site, account or client."""
    using = _PROVIDER_WORDS.get(provider)
    how = f" with {using}" if using else ""
    if second_factor:
        return "Enter the one-time code or answer the prompt yourself, then confirm in Needs you."
    return f"Sign in{how} yourself, check it's the right account, then confirm in Needs you."


def open_sign_in_card(handoff: Mapping[str, Any]) -> dict[str, Any] | None:
    """Put a handoff in the stop queue. Returns the card's id and deadline."""
    who = f"{handoff['client_id']}\0{handoff['target']}".encode()
    second_factor = bool(handoff["second_factor"])
    try:
        card = exception_queue.open_card(
            # The run reference names the sign-in without naming the site.
            f"signin-{hashlib.sha256(who).hexdigest()[:24]}",
            "second_factor" if second_factor else "session_expired",
            sign_in_instructions(str(handoff["provider"]), second_factor=second_factor),
            task_id="Sign-in",
        )
    except (OSError, ValueError) as exc:
        logger.warning("Could not open a sign-in card: {}", type(exc).__name__)
        return None
    return {
        "card_id": card["card_id"],
        "run_ref": card["run_ref"],
        "expires_at": card["deadline_at"],
    }


def _refuse(reason: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "resumed": False, "verified": False, "reason": reason, **extra}


class AuthDelegateRunner:
    """Runs one ``auth_delegate`` step, or hands it to a person."""

    def __init__(
        self,
        *,
        trigger_autofill_fn: Callable[[str, str], bool] | None = None,
        read_vault_secret_fn: Callable[[str, str], bytearray | None] | None = None,
        inject_secret_fn: Callable[[bytearray], bool] | None = None,
        wait_mfa_fn: Callable[[str, str], bool] | None = None,
        verify_signed_in_fn: Callable[[str, str], bool] | None = None,
        observe_account_fn: Callable[[], str] | None = None,
        open_card_fn: Callable[[Mapping[str, Any]], dict[str, Any] | None] | None = None,
    ) -> None:
        self._trigger_autofill = trigger_autofill_fn
        self._read_vault_secret = read_vault_secret_fn
        self._inject_secret = inject_secret_fn
        self._wait_mfa = wait_mfa_fn
        self._verify_signed_in = verify_signed_in_fn
        self._observe_account = observe_account_fn
        self._open_card = open_card_fn

    def _account_reason(self, expected: str, observed: str) -> str | None:
        """Why the account on the screen can't be accepted, or None."""
        if not expected:
            return None
        if not observed.strip():
            return "expected_account_not_observed"
        if observed.strip().lower() != expected:
            return "expected_account_mismatch"
        return None

    def _hand_over(
        self, client: str, target: str, provider: str, reason: str, *, second_factor: bool
    ) -> dict[str, Any]:
        handoff = {
            "client_id": client,
            "target": target,
            "provider": provider,
            "second_factor": second_factor,
        }
        card = self._open_card(handoff) if self._open_card is not None else None
        return {
            "ok": False,
            "resumed": False,
            "verified": False,
            "status": "awaiting_human_signin",
            "capture_suspended": True,
            "reason": reason,
            "provider": provider,
            "mfa_paused": second_factor,
            "secret_handled_in_process": False,
            "instructions": sign_in_instructions(provider, second_factor=second_factor),
            "stop_card": card,
        }

    def execute(self, step: Mapping[str, Any], ctx: AuthRunContext) -> dict[str, Any]:
        """Run one step. ``resumed`` is true only after the page was checked."""
        if step.get("kind") != "auth_delegate":
            return _refuse("not_an_auth_delegate_step")
        # Compare with what the caller sees. Never fill it in from the step.
        if not ctx.active_client_id.strip() or not ctx.active_origin_or_host.strip():
            return _refuse("caller_context_missing")

        client = sanitize_client_id(str(step.get("client_id") or ""))
        active_client = sanitize_client_id(ctx.active_client_id)
        if client != active_client:
            return _refuse(
                "client_tenant_mismatch", expected_client=client, active_client=active_client
            )

        def site(raw: str) -> str:
            return normalize_origin(raw) or normalize_app_id(raw)

        target = site(str(step.get("target_origin_or_host") or ""))
        active_target = site(ctx.active_origin_or_host)
        if not target or target != active_target:
            return _refuse(
                "target_origin_or_host_mismatch",
                expected_target=target,
                active_target=active_target,
            )

        provider = str(step.get("provider") or "sso").strip().lower()
        if provider not in VAULT_AUTH_PROVIDERS:
            return _refuse("unknown_provider")
        method = str(step.get("method") or "auto").strip().lower()
        vault_item_ref = str(step.get("vault_item_ref") or "").strip()
        account = str(step.get("expected_account") or "").strip().lower()
        screen = str(step.get("expected_post_auth_screen_id") or "").strip()
        mfa = ctx.mfa_challenge_present

        def hand_over(reason: str) -> dict[str, Any]:
            return self._hand_over(client, target, provider, reason, second_factor=mfa)

        # A different account is a refusal, signed in or not.
        observed = ctx.observed_account
        if self._account_reason(account, observed) == "expected_account_mismatch":
            return _refuse("expected_account_mismatch", provider=provider)

        if ctx.already_signed_in:
            unproven = self._account_reason(account, observed)
            if unproven is not None:
                return hand_over(unproven)
            if self._verify_signed_in is not None:
                if not self._verify_signed_in(client, screen):
                    return _refuse("signed_in_verification_failed", provider=provider)
            elif not account:
                # Neither an account to compare nor a check to run.
                return hand_over("signed_in_state_not_verified")
            return {
                "ok": True,
                "resumed": True,
                "verified": True,
                "status": "already_signed_in",
                "capture_suspended": False,
                "secret_handled_in_process": False,
            }

        mode = method
        if method == "auto":
            if vault_item_ref and self._read_vault_secret is not None:
                mode = "vault_cli"
            elif provider in ("1password", "bitwarden"):
                mode = "autofill"
            elif provider in ("sso", "passkey", "human_handoff"):
                mode = provider
            else:
                mode = "vault_cli"
        if mode == "vault_cli" and client == "default":
            return _refuse("explicit_client_id_required_for_vault_read", provider=provider)

        # Everything the step needs, checked before anything is touched.
        if self._verify_signed_in is None:
            return hand_over(
                "vdi_guest_requires_human_or_verified_binding"
                if ctx.is_vdi_guest_surface
                else "sign_in_check_not_connected"
            )
        if account and not observed.strip() and self._observe_account is None:
            return hand_over("expected_account_not_observed")
        if mode == "vault_cli":
            if self._read_vault_secret is None or self._inject_secret is None:
                return hand_over("vault_broker_not_connected")
        elif mode == "autofill":
            if self._trigger_autofill is None:
                return hand_over("autofill_not_connected")
        elif mode in ("sso", "passkey", "human_handoff"):
            if self._wait_mfa is None:
                return hand_over("person_must_sign_in")
        else:
            return _refuse("unknown_method", provider=provider)
        if mfa and self._wait_mfa is None:
            return hand_over("second_factor_needs_a_person")

        secret_used = False
        if mode == "vault_cli":
            assert self._read_vault_secret is not None and self._inject_secret is not None
            secret = self._read_vault_secret(provider, vault_item_ref or target)
            if not secret:
                return _refuse("vault_locked_or_item_missing", provider=provider)
            secret_used = True
            try:
                injected = bool(self._inject_secret(secret))
            finally:
                _zero_bytearray(secret)
            if not injected:
                return _refuse("single_attempt_failed_stop_to_avoid_lockout", provider=provider)
        elif self._trigger_autofill is not None and mode != "human_handoff":
            hotkey = _AUTOFILL_HOTKEYS.get(provider, ("", ""))[0 if sys.platform == "darwin" else 1]
            if not self._trigger_autofill(provider, hotkey or mode):
                return _refuse("autofill_or_sso_trigger_failed", provider=provider)

        waited = mfa or mode in ("sso", "passkey", "human_handoff")
        if waited:
            assert self._wait_mfa is not None
            if not self._wait_mfa(client, target):
                return _refuse("mfa_challenge_timed_out", mfa_paused=True, provider=provider)

        if not self._verify_signed_in(client, screen):
            return _refuse("signed_in_verification_failed", provider=provider)
        if self._observe_account is not None:
            observed = str(self._observe_account() or "")
        wrong = self._account_reason(account, observed)
        if wrong is not None:
            return _refuse(wrong, provider=provider)

        return {
            "ok": True,
            "resumed": True,
            "verified": True,
            "status": "signed_in_and_resumed",
            "provider": provider,
            "execution_mode": mode,
            "mfa_paused": waited,
            "capture_suspended": False,
            "secret_handled_in_process": secret_used,
        }
