"""Codex R35: the demo key is bound to its role where it is loaded, before
it signs anything; a key an earlier version archived with one role is never
given the other on first role record; a matching role record needs no write;
a role or issuer record with a repeated key is refused."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from openadapt_flow.execute import keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    DEMO_KEY_DIR,
    archived_issuer,
    bind_key_role,
    fingerprint_of,
    load_or_create_private_key,
    remember_issuer,
)

from .test_execute_key_role_r34 import _ordinary_contract  # noqa: E402


def _role(directory: Path) -> Path:
    return keys.key_dir(directory) / "ed25519.role.json"


def _non_demo_role(directory: Path) -> None:
    key = load_or_create_private_key(directory)
    bind_key_role(directory, key, demo=False)


# 1. P1: the demo key is bound before it is returned or signs anything.


def test_demo_signer_for_binds_the_demo_role(tmp_path: Path):
    from openadapt_flow.offline_seal import demo_signer_for

    demo_signer_for(tmp_path)
    record = json.loads(_role(tmp_path / DEMO_KEY_DIR).read_text("ascii"))
    assert record["demo"] is True


def test_demo_signer_for_refuses_a_non_demo_key(tmp_path: Path):
    from openadapt_flow.offline_seal import demo_signer_for

    _non_demo_role(tmp_path / DEMO_KEY_DIR)
    with pytest.raises(ValueError):
        demo_signer_for(tmp_path)


def test_the_seal_key_refuses_a_demo_key(tmp_path: Path):
    from openadapt_flow.offline_seal import LocalSealError, signer_for

    key = load_or_create_private_key(tmp_path)
    bind_key_role(tmp_path, key, demo=True)
    with pytest.raises(LocalSealError) as caught:
        signer_for(tmp_path, spec="generated")
    assert caught.value.code == "key_role_conflict"


def test_demo_reward_seeding_signs_nothing_with_a_non_demo_key(tmp_path: Path):
    from openadapt_flow.tutorial import seed_demo_reward_signed

    _non_demo_role(tmp_path / DEMO_KEY_DIR)
    with pytest.raises(ValueError):
        seed_demo_reward_signed(tmp_path, None)
    assert not (tmp_path / "contracts").exists()


def test_load_with_a_role_binds_it(tmp_path: Path):
    load_or_create_private_key(tmp_path, demo=False)
    with pytest.raises(ValueError):
        load_or_create_private_key(tmp_path, demo=True)


# 2. P1: an issuer archive beside or above the key directory keeps its role.


def _legacy_demo_key(a: Path) -> keys.Ed25519PrivateKey:
    """A demo key an earlier version made: archived as demo in ``a``, with
    no role record in its own directory."""
    demo_key = load_or_create_private_key(a / DEMO_KEY_DIR)
    remember_issuer(a, demo_key, demo=True)
    assert not _role(a / DEMO_KEY_DIR).exists()
    return demo_key


def test_a_parent_archive_keeps_a_legacy_demo_keys_role(tmp_path: Path):
    a = tmp_path / "a"
    demo_key = _legacy_demo_key(a)
    with pytest.raises(ValueError):
        bind_key_role(a / DEMO_KEY_DIR, demo_key, demo=False)
    assert not _role(a / DEMO_KEY_DIR).exists()
    bind_key_role(a / DEMO_KEY_DIR, demo_key, demo=True)  # its own role is fine


def test_an_ordinary_worker_first_on_a_legacy_demo_key_is_refused(tmp_path: Path):
    from openadapt_flow.reward.worker import RewardWorker

    a, b = tmp_path / "a", tmp_path / "b"
    demo_key = _legacy_demo_key(a)
    contract = _ordinary_contract(tmp_path / "real-contract", a, demo_key)
    with pytest.raises(ValueError):
        RewardWorker(contract, b, key_dir=a / DEMO_KEY_DIR)
    assert not _role(a / DEMO_KEY_DIR).exists()
    assert archived_issuer(b, fingerprint_of(demo_key.public_key())) is None


def test_a_sibling_archive_keeps_a_legacy_keys_role(tmp_path: Path):
    key = load_or_create_private_key(tmp_path)
    remember_issuer(tmp_path, key, demo=False)
    with pytest.raises(ValueError):
        bind_key_role(tmp_path, key, demo=True)
    assert not _role(tmp_path).exists()


# 3. P2: a matching role record is accepted without writing.


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX directory permissions enforced",
)
def test_a_matching_role_record_needs_no_writable_key_dir(tmp_path: Path):
    key = load_or_create_private_key(tmp_path)
    bind_key_role(tmp_path, key, demo=False)
    directory = keys.key_dir(tmp_path)
    directory.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        bind_key_role(tmp_path, key, demo=False)
        with pytest.raises(ValueError):
            bind_key_role(tmp_path, key, demo=True)
    finally:
        directory.chmod(0o700)


# 4. P2: a record with a repeated key is refused.


def _contradictory(key: keys.Ed25519PrivateKey) -> str:
    hex_key = keys._pub_line(key).decode("ascii").strip()
    return f'{{"demo": true, "demo": false, "public_key_hex": "{hex_key}"}}\n'


def test_a_role_record_with_a_repeated_key_is_refused(tmp_path: Path):
    key = load_or_create_private_key(tmp_path)
    role = _role(tmp_path)
    role.write_text(_contradictory(key), encoding="ascii")
    with pytest.raises(ValueError):
        bind_key_role(tmp_path, key, demo=False)
    assert role.read_text(encoding="ascii") == _contradictory(key)


def test_an_issuer_record_with_a_repeated_key_is_no_issuer(tmp_path: Path):
    key = keys.Ed25519PrivateKey.generate()
    fingerprint = fingerprint_of(key.public_key())
    path = keys._issuer_path(tmp_path, fingerprint)
    path.parent.mkdir(parents=True)
    path.write_text(_contradictory(key), encoding="ascii")
    assert archived_issuer(tmp_path, fingerprint) is None
    with pytest.raises(ValueError):
        remember_issuer(tmp_path, key, demo=False)
