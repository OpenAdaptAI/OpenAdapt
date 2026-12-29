"""End-to-end Vault-Delegated Auth runtime for OpenAdapt Desktop.

Treats sign-in steps as first-class inline steps inside any workflow while
never storing passwords or secrets in workflow files, logs, or recordings.

Execution chain:
1. Already signed in? -> Skip sign-in and continue workflow immediately.
2. Verify strict ``(client_id, target_origin_or_host)`` match (refuse mismatch).
3. Mode A (``autofill`` / ``sso``): trigger native password manager autofill or
   SSO sign-in; zero secret bytes enter OpenAdapt.
4. Mode B (``vault_cli`` / OS store): for VDI or native apps where browser
   autofill cannot reach, read from local broker (``1Password op``,
   ``Bitwarden bw``, Windows Credential Manager, macOS Keychain) into an
   ephemeral ``bytearray``, inject without clipboard/logging, and zero the
   buffer in ``finally``. Stops after 1 failed attempt to prevent lockout.
5. Mode C (conditional MFA/passkey): pause ONLY if an interactive challenge
   appears, then automatically resume once ``signed_in_check`` passes.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from openadapt_desktop import child_process
from openadapt_desktop.context_scope import normalize_app_id, normalize_origin, sanitize_client_id
from openadapt_desktop.sensitivity_gate import VAULT_AUTH_PROVIDERS

AUTH_METHODS = ("auto", "autofill", "vault_cli", "sso", "passkey", "human_handoff")

_AUTOFILL_HOTKEYS: dict[str, tuple[str, str]] = {
    # (macOS hotkey, Windows/Linux hotkey)
    "1password": ("cmd+\\", "ctrl+\\"),
    "bitwarden": ("cmd+shift+l", "ctrl+shift+l"),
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
    if prov in ("sso", "passkey", "human_handoff"):
        return {
            "ok": True,
            "ready": True,
            "status_label": "needs_human_sign_in" if prov != "sso" else "configured",
            "provider": prov,
            "mode": prov,
            "message": f"{prov} handoff is configured (run Test sign-in to verify live).",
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
                "message": (
                    "1Password browser/app autofill shortcut is ready. "
                    "Install 1Password CLI ('op') for VDI/unattended vault reads."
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
            "status_label": "tested_successfully" if signed_in else "configured",
            "provider": prov,
            "mode": "vault_cli" if signed_in else "autofill",
            "cli_installed": True,
            "cli_signed_in": signed_in,
            "message": (
                "1Password CLI is signed in and verified for autofill and brokered sign-in."
                if signed_in
                else "1Password CLI installed (not signed in); browser autofill is configured."
            ),
        }
    if prov == "bitwarden":
        bw_path = shutil.which("bw")
        return {
            "ok": True,
            "ready": True,
            "provider": prov,
            "mode": "autofill",
            "cli_installed": bool(bw_path),
            "message": (
                "Bitwarden autofill and CLI are available."
                if bw_path
                else "Bitwarden browser autofill shortcut is ready."
            ),
        }
    if prov == "wincred":
        is_win = sys.platform == "win32"
        return {
            "ok": True,
            "ready": is_win,
            "provider": prov,
            "mode": "vault_cli" if is_win else "unsupported_os",
            "message": (
                "Windows Credential Manager is available on this workstation."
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
            "mode": "vault_cli" if is_mac else "unsupported_os",
            "message": (
                "macOS Keychain is available (attended biometric/keychain prompt may appear)."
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
    """Observed live state passed into ``AuthDelegateRunner.execute``."""

    active_client_id: str
    active_origin_or_host: str
    already_signed_in: bool = False
    mfa_challenge_present: bool = False
    is_vdi_guest_surface: bool = False
    post_login_screen_id: str = ""
    observed_account: str = ""


class AuthDelegateRunner:
    """Executes an inline ``auth_delegate`` workflow step without storing secrets."""

    def __init__(
        self,
        *,
        trigger_autofill_fn: Callable[[str, str], bool] | None = None,
        read_vault_secret_fn: Callable[[str, str], bytearray | None] | None = None,
        inject_secret_fn: Callable[[bytearray], bool] | None = None,
        wait_mfa_fn: Callable[[str, str], bool] | None = None,
        verify_signed_in_fn: Callable[[str, str], bool] | None = None,
    ) -> None:
        self._trigger_autofill = trigger_autofill_fn
        self._read_vault_secret = read_vault_secret_fn
        self._inject_secret = inject_secret_fn
        self._wait_mfa = wait_mfa_fn
        self._verify_signed_in = verify_signed_in_fn

    def execute(
        self,
        step: Mapping[str, Any],
        ctx: AuthRunContext,
    ) -> dict[str, Any]:
        """Run one inline sign-in handoff step and verify the workflow can continue."""
        if step.get("kind") != "auth_delegate":
            return {"ok": False, "resumed": False, "reason": "not_an_auth_delegate_step"}

        expected_client = sanitize_client_id(str(step.get("client_id") or ""))
        active_client = sanitize_client_id(ctx.active_client_id)
        if expected_client != active_client:
            return {
                "ok": False,
                "resumed": False,
                "reason": "client_tenant_mismatch",
                "expected_client": expected_client,
                "active_client": active_client,
            }

        expected_target = normalize_origin(
            str(step.get("target_origin_or_host") or "")
        ) or normalize_app_id(str(step.get("target_origin_or_host") or ""))
        active_target = normalize_origin(ctx.active_origin_or_host) or normalize_app_id(
            ctx.active_origin_or_host
        )
        if not expected_target or expected_target != active_target:
            return {
                "ok": False,
                "resumed": False,
                "reason": "target_origin_or_host_mismatch",
                "expected_target": expected_target,
                "active_target": active_target,
            }

        # 1. Fast-path: already signed in -> skip sign-in and keep running.
        if ctx.already_signed_in:
            return {
                "ok": True,
                "resumed": True,
                "status": "already_signed_in",
                "capture_suspended": False,
                "secret_handled_in_process": False,
            }

        provider = str(step.get("provider") or "sso").strip().lower()
        method = str(step.get("method") or "auto").strip().lower()
        vault_item_ref = str(step.get("vault_item_ref") or "").strip()
        expected_account = str(step.get("expected_account") or "").strip().lower()
        expected_screen = str(step.get("expected_post_auth_screen_id") or "").strip()

        # Verify expected_account if visible before submitting.
        if (
            expected_account
            and ctx.observed_account
            and ctx.observed_account.strip().lower() != expected_account
        ):
            return {
                "ok": False,
                "resumed": False,
                "reason": "expected_account_mismatch",
            }

        secret_in_process = False
        execution_mode = method
        if method == "auto":
            if vault_item_ref and self._read_vault_secret is not None:
                execution_mode = "vault_cli"
            elif provider in ("1password", "bitwarden"):
                execution_mode = "autofill"
            elif provider in ("sso", "passkey", "human_handoff"):
                execution_mode = provider
            else:
                execution_mode = "vault_cli"

        # 2. Execute single sign-in attempt (never retry wrong password -> avoids lockout).
        if execution_mode == "vault_cli":
            if expected_client == "default":
                return {
                    "ok": False,
                    "resumed": False,
                    "reason": "explicit_client_id_required_for_vault_read",
                    "provider": provider,
                }
            if ctx.is_vdi_guest_surface and self._verify_signed_in is None:
                return {
                    "ok": False,
                    "resumed": False,
                    "reason": "vdi_guest_requires_human_or_verified_binding",
                    "provider": provider,
                }
            if self._read_vault_secret is None or self._inject_secret is None:
                return {
                    "ok": False,
                    "resumed": False,
                    "reason": "vault_broker_not_connected",
                    "provider": provider,
                }
            secret_buf = self._read_vault_secret(provider, vault_item_ref or expected_target)
            if not secret_buf:
                return {
                    "ok": False,
                    "resumed": False,
                    "reason": "vault_locked_or_item_missing",
                    "provider": provider,
                }
            secret_in_process = True
            try:
                injected = bool(self._inject_secret(secret_buf))
            finally:
                _zero_bytearray(secret_buf)
            if not injected:
                return {
                    "ok": False,
                    "resumed": False,
                    "reason": "single_attempt_failed_stop_to_avoid_lockout",
                    "provider": provider,
                }
        elif execution_mode in ("autofill", "sso", "passkey"):
            hotkey = _AUTOFILL_HOTKEYS.get(provider, ("", ""))[0 if sys.platform == "darwin" else 1]
            if self._trigger_autofill is not None:
                ok = bool(self._trigger_autofill(provider, hotkey or execution_mode))
                if not ok:
                    return {
                        "ok": False,
                        "resumed": False,
                        "reason": "autofill_or_sso_trigger_failed",
                        "provider": provider,
                    }

        # 3. Conditional MFA / Passkey handoff (pause ONLY if challenge appears).
        mfa_paused = False
        if ctx.mfa_challenge_present or execution_mode in ("passkey", "human_handoff"):
            mfa_paused = True
            if self._wait_mfa is not None:
                cleared = bool(self._wait_mfa(expected_client, expected_target))
                if not cleared:
                    return {
                        "ok": False,
                        "resumed": False,
                        "mfa_paused": True,
                        "reason": "mfa_challenge_timed_out",
                        "provider": provider,
                    }

        # 4. Verify signed-in landing screen before resuming workflow steps.
        if self._verify_signed_in is not None:
            verified = bool(self._verify_signed_in(expected_client, expected_screen))
            if not verified:
                return {
                    "ok": False,
                    "resumed": False,
                    "reason": "signed_in_verification_failed",
                    "provider": provider,
                }
        elif expected_screen and ctx.post_login_screen_id:
            if ctx.post_login_screen_id != expected_screen:
                return {
                    "ok": False,
                    "resumed": False,
                    "reason": "signed_in_screen_mismatch",
                    "provider": provider,
                }

        return {
            "ok": True,
            "resumed": True,
            "status": "signed_in_and_resumed",
            "provider": provider,
            "execution_mode": execution_mode,
            "mfa_paused": mfa_paused,
            "capture_suspended": False,
            "secret_handled_in_process": secret_in_process,
        }
