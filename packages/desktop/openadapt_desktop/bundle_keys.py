"""OS-protected keys for sealed local workflow artifacts.

The bundle keeps only ciphertext and integrity metadata.  The corresponding
passphrase is referenced by the Desktop bundle id and remains in the platform
credential store; it is injected into a child Flow process only for the exact
operation that needs it.
"""

from __future__ import annotations

import secrets
from pathlib import Path

# Look the keyring helpers up on the module at call time. Binding them by name
# would bypass the test suite's in-memory keyring and reach the OS keychain.
from openadapt_desktop.auth import store as _store

_ACCOUNT_PREFIX = "bundle-key|"


class BundleKeyError(RuntimeError):
    """A sealed bundle key could not be stored or recovered safely."""


def _account(bundle_id: str) -> str:
    if not bundle_id or any(char in bundle_id for char in "\r\n"):
        raise BundleKeyError("Invalid workflow identifier for protected key storage")
    return f"{_ACCOUNT_PREFIX}{bundle_id}"


def load_bundle_key(bundle_id: str) -> str | None:
    """Return the protected key for ``bundle_id``, if this machine owns it."""

    return _store._kr_get(_store._keyring(), _account(bundle_id))


def store_bundle_key(bundle_id: str, key: str) -> None:
    """Persist one key or fail closed when no OS credential store is available."""

    if not key:
        raise BundleKeyError("A non-empty bundle key is required")
    if not _store._kr_set(_store._keyring(), _account(bundle_id), key):
        raise BundleKeyError(
            "This computer's protected credential store is unavailable; "
            "the workflow was not sealed."
        )


def bundle_key_exists(bundle_id: str) -> bool:
    """Whether a key is stored for ``bundle_id``. Raises when that can't be read.

    A read that fails is not an absent key: saving over it, or removing it
    after a failed save, could lock a person out of an earlier workflow.
    """

    exists = _store.entry_exists(_account(bundle_id))
    if exists is None:
        raise BundleKeyError(
            "This computer's protected credential store couldn't be read, so nothing was saved."
        )
    return exists


def _store_new_bundle_key(bundle_id: str, key: str) -> None:
    """Persist a key for a new version, and never replace one already there."""

    if bundle_key_exists(bundle_id):
        raise BundleKeyError("Another workflow version already uses this key name.")
    store_bundle_key(bundle_id, key)


def generate_bundle_key(bundle_id: str) -> str:
    """Create and persist a high-entropy passphrase for a new sealed artifact."""

    key = secrets.token_urlsafe(48)
    _store_new_bundle_key(bundle_id, key)
    return key


def copy_bundle_key(source_bundle_id: str, destination_bundle_id: str) -> None:
    """Give an exact encrypted version access to its source artifact key."""

    key = load_bundle_key(source_bundle_id)
    if key is None:
        raise BundleKeyError(
            "The encrypted source workflow key is unavailable on this computer."
        )
    _store_new_bundle_key(destination_bundle_id, key)


def delete_bundle_key(bundle_id: str) -> None:
    """Remove a key created for a version that failed before publication."""

    _store._kr_delete(_store._keyring(), _account(bundle_id))


def bundle_key_environment(bundle_id: str) -> dict[str, str]:
    """Return the narrow Flow environment override for an encrypted bundle."""

    key = load_bundle_key(bundle_id)
    return {"OPENADAPT_BUNDLE_KEY": key} if key else {}


def run_environment(bundle_id: str, data_dir: Path) -> dict[str, str]:
    """The bundle's key plus the call checks and voice apps from Settings."""

    from openadapt_desktop.call_detection_service import CallDetectionService

    return {**CallDetectionService(data_dir).run_environment(), **bundle_key_environment(bundle_id)}
