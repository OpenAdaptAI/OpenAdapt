"""Decides which screens and fields discovery must not look at.

Each blocked surface has one class:

- ``secrets``: passwords, API keys and tokens, private keys
- ``auth_challenge``: sign-in screens, one-time codes, password managers,
  the operating system's secure desktop, private browser windows
- ``payment``: card numbers and card fields
- ``phi_pii``: government ids, patient portals
- ``private_comms``: personal messages and webmail, banking, payroll

Two kinds of rule apply:

- Always blocked. No setting, approval or organization policy lifts these:
  password fields, password managers, the secure desktop, private browser
  windows, one-time-code and card fields, card numbers, keys and tokens.
- Blocked by default. Patient portals, banking and payroll sites are blocked
  until an approved scope names that site, because for a clinic or a finance
  team the portal is the work. When the workspace has a kind of work (a
  vertical pack), that must include the site too, so an approval meant for a
  clinic doesn't open its portal in an IT workspace. This lifts only the block
  on the site. Every other rule still applies on its pages.

The module also builds the ``auth_delegate`` step, which describes a sign-in a
person does. It never holds a password.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Sequence

from openadapt_desktop.context_scope import (
    app_key,
    is_browser_app,
    matching_origin_patterns,
    normalize_app_id,
    normalize_origin,
    sanitize_client_id,
)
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

_PASSWORD_MANAGER_KEYS = frozenset(app_key(a) for a in PASSWORD_MANAGER_APPS)

#: Personal messages and webmail. An approved scope doesn't lift these.
PERSONAL_COMMS_DOMAINS = (
    "mail.google.com",
    "mail.yahoo.com",
    "web.whatsapp.com",
    "messenger.com",
    "signal.org",
)

#: Blocked until an approved scope names the site.
FINANCE_AND_HR_DOMAINS = (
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
    "workday.com",
    "myworkday.com",
    "adp.com",
    "gusto.com",
)
#: Patient portals run on many hosts, so a word in the host name marks them.
HEALTH_PORTAL_WORDS = ("mychart", "patientportal")
#: What a vertical pack may list in ``allowed_sensitivity_overrides``.
APPROVABLE_SITES = (*FINANCE_AND_HR_DOMAINS, *HEALTH_PORTAL_WORDS)

PRIVATE_APPS = frozenset({"messages", "whatsapp", "signal", "telegram", "imessage"})

_AUTH_CHROME_RE = re.compile(
    r"(?i)\b(?:sign\s*in|log\s*in|enter\s+password|password|passcode|authenticator|"
    r"approve\s+sign|two[- ]factor|2fa|mfa\s+code|verification\s+code|recovery\s+key|"
    r"unlock\s+vault|1password|bitwarden|keepass|lastpass|keeper|"
    r"user\s+account\s+control|credential\s+ui|incognito|inprivate|yubikey|passkey)\b"
)
#: A private window, in the words the browsers put in its title.
_PRIVATE_WINDOW_RE = re.compile(r"(?i)\b(?:incognito|inprivate|private\s+browsing)\b")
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
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}")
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


def _in_domain(host: str, domains: Sequence[str]) -> bool:
    name = host.split(":", 1)[0].removeprefix("*.")
    return any(name == d or name.endswith(f".{d}") for d in domains)


def default_blocked_site(origin: str) -> tuple[str, str] | None:
    """``(class, reason)`` for a site blocked until a scope names it."""
    host = normalize_origin(origin)
    if not host:
        return None
    if any(word in host for word in HEALTH_PORTAL_WORDS):
        return "phi_pii", "health_portal_domain"
    if _in_domain(host, FINANCE_AND_HR_DOMAINS):
        return "private_comms", "finance_or_hr_domain"
    return None


def scope_names_site(origin: str, approved_origins: Sequence[str]) -> bool:
    """Whether an approved scope names this default-blocked site itself.

    ``mychart.clinic.example`` and ``*.chase.com`` name one. ``*.clinic.example``
    doesn't name ``mychart.clinic.example``: a broad approval must not open a
    patient portal by accident.
    """
    return any(
        not pattern.startswith("*.") or default_blocked_site(pattern) is not None
        for pattern in matching_origin_patterns(origin, approved_origins)
    )


def pack_allows_site(origin: str, pack_sites: Sequence[str]) -> bool:
    """Whether a workspace's pack lists this default-blocked site as its work."""
    host = normalize_origin(origin)
    return any(
        site in host if site in HEALTH_PORTAL_WORDS else _in_domain(host, (site,))
        for site in pack_sites
    )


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
    approved_origins: Sequence[str] = (),
    pack_sites: Sequence[str] | None = None,
) -> SensitivityDecision:
    """Classify one surface or input, in memory, before anything stores it.

    ``approved_origins`` are the site patterns in force for this workspace,
    after any organization policy narrowed them. ``pack_sites`` are the
    default-blocked sites this workspace's kind of work includes, or ``None``
    when the workspace has no pack. A pack only narrows: a named site outside
    it stays blocked, and a pack never opens a site nobody named.
    """
    active = set(enabled_classes or SENSITIVITY_CLASSES)
    app = app_key(app_owner)
    origin_norm = normalize_origin(browser_origin)
    browser = is_browser_app(app_owner)

    # 1. Always blocked.
    if is_password_field or not typing_produced_readable_text:
        return SensitivityDecision(True, "secrets", "os_password_or_masked_input", True)
    if (
        is_secure_desktop
        or is_incognito
        or (browser and _PRIVATE_WINDOW_RE.search(window_title or ""))
    ):
        return SensitivityDecision(True, "auth_challenge", "os_secure_or_incognito_surface", False)
    if app in _PASSWORD_MANAGER_KEYS:
        return SensitivityDecision(True, "auth_challenge", "password_manager_surface", True)
    # The attribute may hold several tokens, such as "billing cc-number".
    for token in str(autocomplete or "").lower().split():
        if token in SENSITIVE_AUTOCOMPLETE:
            s_class, reason = SENSITIVE_AUTOCOMPLETE[token]
            return SensitivityDecision(
                True,
                s_class,
                reason,
                suggest_auth_delegate=s_class in ("secrets", "auth_challenge"),
            )
    if field_value:
        if is_luhn_card_number(field_value):
            return SensitivityDecision(True, "payment", "payment_card_detected")
        if any(
            pattern.search(field_value) for pattern in (_PEM_RE, _JWT_RE, _API_TOKEN_RE, _BEARER_RE)
        ):
            return SensitivityDecision(True, "secrets", "token_or_key_detected")

    # 2. Personal messages and webmail.
    if "private_comms" in active:
        if app in PRIVATE_APPS:
            return SensitivityDecision(True, "private_comms", "private_messaging_app")
        if origin_norm and _in_domain(origin_norm, PERSONAL_COMMS_DOMAINS):
            return SensitivityDecision(True, "private_comms", "personal_comms_domain")

    # 3. Patient portals, banking and payroll, unless a scope names the site.
    site = default_blocked_site(origin_norm)
    if (
        site is not None
        and site[0] in active
        and not (
            scope_names_site(origin_norm, approved_origins)
            and (pack_sites is None or pack_allows_site(origin_norm, pack_sites))
        )
    ):
        return SensitivityDecision(True, *site)

    # 4. Sign-in screens, from the title and labels.
    surface_text = "\n".join(
        t for t in (window_title, control_label, vdi_header_text, vdi_roi_text) if t
    )
    if _MASKED_DOTS_RE.search(surface_text):
        return SensitivityDecision(True, "secrets", "masked_password_dots", True)
    if "auth_challenge" in active and _AUTH_CHROME_RE.search(surface_text):
        return SensitivityDecision(True, "auth_challenge", "auth_or_login_chrome", True)

    # 5. Government ids.
    if (
        field_value
        and "phi_pii" in active
        and (_SSN_RE.search(field_value) or _SIN_RE.search(field_value))
    ):
        return SensitivityDecision(True, "phi_pii", "gov_id_detected")

    return SensitivityDecision(False, "work_structural", "allowed")


def _is_account_name(text: str) -> bool:
    """An email address, or a user name that doesn't look like a password."""
    if len(text) > 254 or _API_TOKEN_RE.search(text) or _JWT_RE.search(text):
        return False
    if _EMAIL_RE.fullmatch(text):
        return True
    return bool(re.fullmatch(r"[A-Za-z0-9._-]+", text)) and not is_secret_like_value(text)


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
    """Describe one sign-in, without a password.

    The step belongs to one client and one site, and
    :class:`openadapt_desktop.auth_delegate.AuthDelegateRunner` refuses it
    anywhere else.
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
    # A dropped account would turn the account check off, so refuse instead.
    account = str(expected_account or "").strip()
    if account and not _is_account_name(account):
        return {
            "ok": False,
            "error": "expected_account must be an email address or a plain user name",
        }
    # Never allow raw secrets in account_hint or vault_item_ref.
    safe_hint = re.sub(r"[^a-zA-Z0-9._@-]", "", str(account_hint or "").strip())[:48]
    if safe_hint and is_secret_like_value(safe_hint):
        safe_hint = ""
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
    if account:
        step["expected_account"] = account
    if safe_hint:
        step["account_hint"] = safe_hint
    if expected_post_auth_screen_id:
        step["expected_post_auth_screen_id"] = str(expected_post_auth_screen_id).strip()[:64]
    return {"ok": True, "step": step}
