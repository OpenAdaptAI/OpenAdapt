"""Universal Sensitivity Firewall and Vault-Delegated Auth for OpenAdapt Desktop.

Classifies desktop, browser, clipboard, and VDI surfaces into explicit
sensitivity classes before any discovery or model call runs:
- ``secrets`` (passwords, API/AWS/Stripe/GitHub/Bearer tokens, JWTs, PEM/SSH keys)
- ``auth_challenge`` (MFA/TOTP/2FA prompts, login/vault chrome, UAC/secure desktop)
- ``payment`` (Luhn-validated credit/debit cards, CVV/CSC fields)
- ``phi_pii`` (SSNs, SINs, emails, phone numbers, IPv4s, medical portals)
- ``private_comms`` (banking, personal webmail/chat, HR/payroll portals)

Also provides typed Vault-Delegated Auth step builders so workflows hand sign-in
off to 1Password, Bitwarden, Windows Credential Manager, macOS Keychain,
Passkeys, SSO, or human handoff without OpenAdapt storing credentials.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Sequence

from openadapt_desktop.context_scope import normalize_app_id, normalize_origin, sanitize_client_id
from openadapt_desktop.virality_ugc import scan_for_pii

SENSITIVITY_CLASSES = (
    "secrets",
    "auth_challenge",
    "payment",
    "phi_pii",
    "private_comms",
)

VAULT_AUTH_PROVIDERS = (
    "1password",
    "bitwarden",
    "wincred",
    "keychain",
    "passkey",
    "sso",
    "human_handoff",
)

PASSWORD_MANAGER_APPS = frozenset(
    {
        "1password",
        "bitwarden",
        "keepass",
        "keepassxc",
        "lastpass",
        "keeper",
        "dashlane",
        "keychain access",
        "windows security",
        "credentialuibroker",
    }
)

SENSITIVE_AUTOCOMPLETE = {
    "current-password": ("secrets", "autocomplete_password"),
    "new-password": ("secrets", "autocomplete_password"),
    "one-time-code": ("auth_challenge", "autocomplete_otp"),
    "cc-number": ("payment", "autocomplete_cc_number"),
    "cc-csc": ("payment", "autocomplete_cc_csc"),
    "cc-exp": ("payment", "autocomplete_cc_exp"),
}

PRIVATE_DOMAIN_TOKENS = (
    "chase.com",
    "bankofamerica.com",
    "wellsfargo.com",
    "td.com",
    "rbcroyalbank.com",
    "scotiabank.com",
    "bmo.com",
    "cibc.com",
    "paypal.com",
    "venmo.com",
    "mail.google.com",
    "mail.yahoo.com",
    "web.whatsapp.com",
    "messenger.com",
    "signal.org",
    "mychart",
    "patientportal",
    "workday.com",
    "adp.com",
    "gusto.com",
)

PRIVATE_APPS = frozenset({"messages", "whatsapp", "signal", "telegram", "imessage"})

_AUTH_CHROME_RE = re.compile(
    r"(?i)\b(?:sign\s*in|log\s*in|enter\s+password|password|passcode|authenticator|"
    r"approve\s+sign|two[- ]factor|2fa|mfa\s+code|verification\s+code|recovery\s+key|"
    r"unlock\s+vault|1password|bitwarden|keepass|lastpass|keeper|"
    r"user\s+account\s+control|credential\s+ui|incognito|inprivate|yubikey|passkey)\b"
)
_MASKED_DOTS_RE = re.compile(r"(?:[•●*]{4,})")
_OTP_RE = re.compile(r"^\d{4,8}$")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_SIN_RE = re.compile(r"\b\d{3}[-\s]\d{3}[-\s]\d{3}\b")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_PEM_RE = re.compile(r"-----BEGIN\s+(?:[A-Z0-9 ]+\s+)?PRIVATE KEY-----")
_API_TOKEN_RE = re.compile(
    r"\b(?:AKIA[0-9A-Z]{16}|sk_(?:live|test)_[A-Za-z0-9]{16,}|rk_(?:live|test)_[A-Za-z0-9]{16,}|"
    r"ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}\b")
_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts = Counter(text)
    length = len(text)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def _char_class_count(text: str) -> int:
    classes = 0
    if any(c.islower() for c in text):
        classes += 1
    if any(c.isupper() for c in text):
        classes += 1
    if any(c.isdigit() for c in text):
        classes += 1
    if any(not c.isalnum() for c in text):
        classes += 1
    return classes


def is_luhn_card_number(text: str) -> bool:
    """Return True if ``text`` contains a Luhn-valid 13-19 digit payment card number."""
    for match in _CARD_CANDIDATE_RE.finditer(text or ""):
        digits = re.sub(r"\D", "", match.group(0))
        if not (13 <= len(digits) <= 19):
            continue
        total = 0
        reverse_digits = digits[::-1]
        for idx, ch in enumerate(reverse_digits):
            n = int(ch)
            if idx % 2 == 1:
                n *= 2
                if n > 9:
                    n -= 9
            total += n
        if total % 10 == 0:
            return True
    return False


def is_secret_like_value(text: str, *, in_auth_context: bool = False) -> bool:
    """Detect passwords, tokens, keys, payment cards, OTPs, and PII in RAM."""
    s = str(text or "").strip()
    if not s:
        return False
    if _MASKED_DOTS_RE.search(s):
        return True
    if _PEM_RE.search(s) or _JWT_RE.search(s) or _API_TOKEN_RE.search(s) or _BEARER_RE.search(s):
        return True
    if is_luhn_card_number(s):
        return True
    if _SSN_RE.search(s) or _SIN_RE.search(s):
        return True
    if _OTP_RE.match(s) and (in_auth_context or len(s) in (6, 7, 8)):
        return True
    # Fixed entropy & complexity check: catches short (8-15 char) passwords too.
    if " " not in s and len(s) >= 8:
        if _char_class_count(s) >= 3 and _shannon_entropy(s) >= 2.8:
            return True
        if len(s) >= 12 and _shannon_entropy(s) >= 3.2:
            return True
    if scan_for_pii(s):
        return True
    return False


@dataclass(frozen=True)
class SensitivityDecision:
    blocked: bool
    sensitivity_class: str  # One of SENSITIVITY_CLASSES or "work_structural"
    reason: str
    suggest_auth_delegate: bool = False


def evaluate_sensitivity(
    *,
    app_owner: str = "",
    browser_origin: str = "",
    window_title: str = "",
    control_label: str = "",
    autocomplete: str = "",
    field_value: str = "",
    vdi_header_text: str = "",
    vdi_roi_text: str = "",
    is_password_field: bool = False,
    is_secure_desktop: bool = False,
    is_incognito: bool = False,
    typing_produced_readable_text: bool = True,
    enabled_classes: Sequence[str] = SENSITIVITY_CLASSES,
    private_domain_overrides: Sequence[str] = (),
) -> SensitivityDecision:
    """Classify a UI surface or input before anything is processed or stored.

    ``private_domain_overrides`` lists entries of ``PRIVATE_DOMAIN_TOKENS``
    that are ordinary work for this workspace, such as a patient portal in a
    clinic. The caller passes them only for a site a person approved. They
    lift the private-site rule and nothing else: password, sign-in, payment
    and ID checks still apply.
    """
    active = set(enabled_classes or SENSITIVITY_CLASSES)
    app_norm = normalize_app_id(app_owner)
    origin_norm = normalize_origin(browser_origin)

    # 1. OS security traits & password managers (always blocked for secrets/auth).
    if is_password_field or not typing_produced_readable_text:
        return SensitivityDecision(True, "secrets", "os_password_or_masked_input", True)
    if is_secure_desktop or is_incognito:
        return SensitivityDecision(True, "auth_challenge", "os_secure_or_incognito_surface", False)
    if app_norm in PASSWORD_MANAGER_APPS:
        return SensitivityDecision(True, "auth_challenge", "password_manager_surface", True)

    # 2. Browser autocomplete metadata.
    ac = str(autocomplete or "").strip().lower()
    if ac in SENSITIVE_AUTOCOMPLETE:
        s_class, reason = SENSITIVE_AUTOCOMPLETE[ac]
        if s_class in active or s_class == "secrets":
            return SensitivityDecision(
                True,
                s_class,
                reason,
                suggest_auth_delegate=s_class in ("secrets", "auth_challenge"),
            )

    # 3. Private-context exclusions (banking, personal messaging, HR/medical).
    if "private_comms" in active:
        if app_norm in PRIVATE_APPS:
            return SensitivityDecision(True, "private_comms", "private_messaging_app")
        lifted = set(private_domain_overrides)
        if origin_norm and any(
            tok in origin_norm for tok in PRIVATE_DOMAIN_TOKENS if tok not in lifted
        ):
            return SensitivityDecision(True, "private_comms", "private_or_regulated_domain")

    # 4. Auth / login / MFA chrome detection in titles or VDI header/ROI.
    surface_text = "\n".join(
        t for t in (window_title, control_label, vdi_header_text, vdi_roi_text) if t
    )
    if _MASKED_DOTS_RE.search(surface_text):
        return SensitivityDecision(True, "secrets", "masked_password_dots", True)
    if "auth_challenge" in active and _AUTH_CHROME_RE.search(surface_text):
        return SensitivityDecision(True, "auth_challenge", "auth_or_login_chrome", True)

    # 5. Field value inspection (in RAM only).
    if field_value:
        if "payment" in active and is_luhn_card_number(field_value):
            return SensitivityDecision(True, "payment", "payment_card_detected")
        if _PEM_RE.search(field_value) or _JWT_RE.search(field_value) or _API_TOKEN_RE.search(
            field_value
        ):
            return SensitivityDecision(True, "secrets", "token_or_key_detected")
        if "phi_pii" in active and (_SSN_RE.search(field_value) or _SIN_RE.search(field_value)):
            return SensitivityDecision(True, "phi_pii", "gov_id_detected")

    return SensitivityDecision(False, "work_structural", "allowed")


def build_auth_delegate_step(
    *,
    client_id: str,
    origin_or_host: str,
    provider: str = "sso",
    method: str = "auto",
    vault_item_ref: str = "",
    expected_account: str = "",
    expected_post_auth_screen_id: str = "",
    account_hint: str = "",
) -> dict[str, Any]:
    """Build a typed inline Vault-Delegated Auth workflow step (zero secrets stored).

    Binds strictly to ``(client_id, exact origin_or_host)`` so one client's
    credential reference can never be replayed on another site or tenant.
    """
    prov = str(provider or "sso").strip().lower()
    if prov not in VAULT_AUTH_PROVIDERS:
        return {
            "ok": False,
            "error": f"provider must be one of: {', '.join(VAULT_AUTH_PROVIDERS)}",
        }
    target = normalize_origin(origin_or_host) or normalize_app_id(origin_or_host)
    if not target:
        return {"ok": False, "error": "origin_or_host is required"}
    client_slug = sanitize_client_id(client_id)
    # Never allow raw secrets in account_hint, expected_account, or vault_item_ref.
    safe_hint = re.sub(r"[^a-zA-Z0-9._@-]", "", str(account_hint or "").strip())[:48]
    if safe_hint and is_secret_like_value(safe_hint):
        safe_hint = ""
    safe_acct = re.sub(r"[^a-zA-Z0-9._@-]", "", str(expected_account or "").strip())[:48]
    if safe_acct and is_secret_like_value(safe_acct):
        safe_acct = ""
    safe_ref = str(vault_item_ref or "").strip()[:96]
    if safe_ref and not re.match(
        r"^(?:op://|bw:|wincred:|keychain:)[A-Za-z0-9._/@ -]{2,88}$", safe_ref
    ):
        safe_ref = ""
    step: dict[str, Any] = {
        "kind": "auth_delegate",
        "client_id": client_slug,
        "target_origin_or_host": target,
        "provider": prov,
        "method": str(method or "auto").strip().lower(),
        "capture_suspended": True,
        "verify_signed_in_surface": True,
        "stores_secret": False,
    }
    if safe_ref:
        step["vault_item_ref"] = safe_ref
    if safe_acct:
        step["expected_account"] = safe_acct
    if safe_hint:
        step["account_hint"] = safe_hint
    if expected_post_auth_screen_id:
        step["expected_post_auth_screen_id"] = str(expected_post_auth_screen_id).strip()[:64]
    return {"ok": True, "step": step}
