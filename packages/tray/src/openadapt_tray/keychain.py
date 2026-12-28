"""OS keychain access for the hosted ingest token.

Secrets are NEVER written to ``tray.json`` / ``config.toml``. The ingest token
lives in the OS secure store (macOS Keychain / Windows Credential Manager /
Linux Secret Service) via ``keyring``, under the SAME service name the desktop
app's ``engine/auth/store.py`` uses so both surfaces share one credential.

Resolution precedence for reads (mirrors the desktop ``push`` tool):
    ``OPENADAPT_INGEST_TOKEN`` env var → keychain entry for the host.
"""

import os

# Shared with the desktop app (spec §3a/§3e): service "ai.openadapt.desktop",
# account keyed by hosted host.
KEYCHAIN_SERVICE = "ai.openadapt.desktop"
ENV_INGEST_TOKEN = "OPENADAPT_INGEST_TOKEN"
_INSECURE_BACKEND_MARKERS = ("fail", "null", "plaintext")

try:
    import keyring

    KEYRING_AVAILABLE = True
except Exception:  # pragma: no cover - keyring backend may be unavailable
    keyring = None  # type: ignore[assignment]
    KEYRING_AVAILABLE = False


def _account(host: str) -> str:
    """Normalize a hosted host into a keychain account key."""
    return (host or "").rstrip("/")


def _backend_is_secure() -> bool:
    """Return True only when keyring resolves to a real secure backend.

    Fails closed when keyring falls back to ``fail.Keyring``, ``null.Keyring``,
    or any ``plaintext`` backend so credentials are never silently stored in
    plaintext.
    """
    if not KEYRING_AVAILABLE or keyring is None:
        return False
    get_keyring = getattr(keyring, "get_keyring", None)
    if not callable(get_keyring):
        return True
    try:
        backend = get_keyring()
    except Exception as e:
        print(f"Keychain backend check failed: {e}")
        return False
    if backend is None:
        return False
    backend_type = type(backend)
    full_name = f"{backend_type.__module__}.{backend_type.__qualname__}".lower()
    if any(marker in full_name for marker in _INSECURE_BACKEND_MARKERS):
        print(
            "Refusing insecure keyring backend: "
            f"{backend_type.__module__}.{backend_type.__qualname__}"
        )
        return False
    return True


def get_ingest_token(host: str) -> str | None:
    """Resolve the ingest token for a hosted host.

    Args:
        host: The hosted base URL (e.g. ``https://app.openadapt.ai``).

    Returns:
        The bearer token, or ``None`` if unset.
    """
    env = os.environ.get(ENV_INGEST_TOKEN)
    if env:
        return env

    if not _backend_is_secure():
        return None
    try:
        return keyring.get_password(KEYCHAIN_SERVICE, _account(host))
    except Exception as e:  # pragma: no cover - backend errors
        print(f"Keychain read failed: {e}")
        return None


def set_ingest_token(host: str, token: str) -> bool:
    """Store the ingest token for a hosted host in the OS keychain.

    Args:
        host: The hosted base URL.
        token: The bearer token to store.

    Returns:
        True if stored successfully.
    """
    if not _backend_is_secure():
        return False
    try:
        keyring.set_password(KEYCHAIN_SERVICE, _account(host), token)
        return True
    except Exception as e:  # pragma: no cover - backend errors
        print(f"Keychain write failed: {e}")
        return False


def clear_ingest_token(host: str) -> bool:
    """Remove the stored ingest token for a hosted host.

    Allowed on any available keyring backend so legacy plaintext tokens can
    always be removed cleanly even when reads and writes fail closed.

    Args:
        host: The hosted base URL.

    Returns:
        True if removed (or already absent).
    """
    if not KEYRING_AVAILABLE or keyring is None:
        return False
    try:
        keyring.delete_password(KEYCHAIN_SERVICE, _account(host))
        return True
    except keyring.errors.PasswordDeleteError:
        # keyring raises this when the entry is absent. The contract is "removed
        # OR already absent", so this IS the success case -- returning False here
        # made a signed-out tray look like a failed sign-out.
        return True
    except Exception as e:  # pragma: no cover - backend errors
        print(f"Keychain delete failed: {e}")
        return False


def has_ingest_token(host: str) -> bool:
    """Return True if an ingest token is resolvable for the host."""
    return get_ingest_token(host) is not None
