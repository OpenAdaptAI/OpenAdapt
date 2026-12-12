"""Codex R43: a role record an earlier version named for the key file is
found whatever the key file is called now; a private key hard-linked
elsewhere is refused; a repeat bind never returns while another binder is
still publishing; a role lock is taken in the directory held open, however
it is renamed; a ``Keys`` or ``DEMO`` spelled in another case, and a
configured key file, check the other slot beside them; the key and its
public half come from and go to the slot held open; and a record published
by rename under a lock is removed when the lock cannot be released."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from openadapt_flow import seal_keys  # noqa: E402
from openadapt_flow.execute import _key_files, _key_lock, keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    DEMO_KEY_DIR,
    load_or_create_private_key,
)

from .test_execute_key_role_r35 import _role  # noqa: E402
from .test_execute_key_role_r38 import _hex, _pem, _write_pem  # noqa: E402
from .test_execute_key_role_r41 import _linked_home  # noqa: E402
from .test_execute_key_role_r42 import _case_insensitive  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_FDS = pytest.mark.skipif(not keys._LINK_AT, reason="needs directory descriptors")


def _record(key: keys.Ed25519PrivateKey, *, demo: bool) -> str:
    return json.dumps({"public_key_hex": _hex(key), "demo": demo})


def _hashed(name: str) -> str:
    return f"pem-{hashlib.sha256(name.encode()).hexdigest()[:32]}.role.json"


# 1. P1: a legacy record is found however the key file is spelled now.


@_POSIX
@pytest.mark.parametrize("legacy", ["named", "hashed"])
def test_a_legacy_record_for_a_renamed_key_file_is_still_read(
    tmp_path: Path, legacy: str
):
    key = keys.Ed25519PrivateKey.generate()
    pem = _write_pem(tmp_path / "vault" / "new.pem", key)
    name = "old.pem.role.json" if legacy == "named" else _hashed("old.pem")
    (pem.parent / name).write_text(_record(key, demo=True), "ascii")
    home = _linked_home(tmp_path / "home", pem)
    with pytest.raises(ValueError):
        load_or_create_private_key(home, demo=False)
    assert not _role(home).exists()


@_POSIX
def test_a_legacy_hashed_record_is_read_through_another_case(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    if not _case_insensitive(vault):
        pytest.skip("needs a case-insensitive file system")
    key = keys.Ed25519PrivateKey.generate()
    _write_pem(vault / "Stockroom.pem", key)
    (vault / _hashed("Stockroom.pem")).write_text(_record(key, demo=True), "ascii")
    home = _linked_home(tmp_path / "home", vault / "stockroom.pem")
    with pytest.raises(ValueError):
        load_or_create_private_key(home, demo=False)
    assert not _role(home).exists()


# 2. P1: a private key hard-linked into another directory is refused.


@_POSIX
def test_a_private_key_hard_linked_into_two_vaults_gets_no_role(tmp_path: Path):
    key = keys.Ed25519PrivateKey.generate()
    one = _write_pem(tmp_path / "vault1" / "k.pem", key)
    two = tmp_path / "vault2" / "k.pem"
    two.parent.mkdir()
    os.link(one, two)
    one.chmod(0o600)
    with pytest.raises(ValueError):
        load_or_create_private_key(_linked_home(tmp_path / "h1", one), demo=True)
    with pytest.raises(ValueError):
        load_or_create_private_key(_linked_home(tmp_path / "h2", two), demo=False)
    with pytest.raises(seal_keys.KeyUnavailable) as raised:
        seal_keys.resolve_signer(f"file:{two}", home=tmp_path / "seal")
    assert raised.value.code == "key_role_conflict"
    assert not list(one.parent.glob("*.role.json"))
    assert not list(two.parent.glob("*.role.json"))


# 3. P1: a repeat bind waits for a binder that is still publishing.


@_POSIX
def test_a_repeat_bind_waits_for_the_role_lock(tmp_path: Path):
    home = tmp_path / "home"
    load_or_create_private_key(home, demo=False)
    done = threading.Event()

    def repeat() -> None:
        load_or_create_private_key(home, demo=False)
        done.set()

    with keys._owned_dir_lock(home.resolve() / keys._ROLE_LOCK_NAME):
        worker = threading.Thread(target=repeat)
        worker.start()
        assert not done.wait(0.5)  # every record is there, but not committed
    worker.join(30)
    assert done.is_set()


# 4. P1: the role lock is taken in the directory held open.


@_POSIX
@_FDS
def test_a_vault_renamed_during_first_use_is_locked_where_the_key_was_read(
    tmp_path: Path, monkeypatch
):
    vault = tmp_path / "vault"
    pem = _write_pem(vault / "x.pem", keys.Ed25519PrivateKey.generate())
    home = _linked_home(tmp_path / "home", pem)
    moved = tmp_path / "vault2"
    real_check = keys.PinnedKeyDir.check_role
    real_acquire = keys._acquire_owned_dir
    locked: list[int] = []

    def check_then_rename(self, key, *, demo):
        real_check(self, key, demo=demo)
        if not moved.exists():
            vault.rename(moved)
            vault.mkdir()

    def acquire(lock_dir, **kwargs):
        token = real_acquire(lock_dir, **kwargs)
        if token is not None and lock_dir.name == keys._ROLE_LOCK_NAME:
            locked.append(os.stat(lock_dir.parent).st_ino)
        return token

    monkeypatch.setattr(keys.PinnedKeyDir, "check_role", check_then_rename)
    monkeypatch.setattr(_key_lock, "_acquire_owned_dir", acquire)
    load_or_create_private_key(home, demo=False)
    assert os.stat(moved).st_ino in locked
    assert os.stat(vault).st_ino not in locked


# 5. P1: physical siblings are found in any case, and for a file signer.


@_POSIX
def test_a_pem_link_into_a_demo_slot_in_another_case_checks_the_machine_slot(
    tmp_path: Path,
):
    worker = tmp_path / "worker"
    key = load_or_create_private_key(worker, demo=False)
    _write_pem(_pem(worker / DEMO_KEY_DIR), key)
    if not _case_insensitive(worker):
        pytest.skip("needs a case-insensitive file system")
    alias = _linked_home(tmp_path / "alias", worker / "DEMO" / "KEYS" / "ed25519.pem")
    with pytest.raises(ValueError):
        load_or_create_private_key(alias, demo=True)
    assert not _role(worker / DEMO_KEY_DIR).exists()
    assert not _role(alias).exists()


@_POSIX
def test_a_file_signer_in_a_demo_slot_checks_the_machine_slot(tmp_path: Path):
    worker = tmp_path / "worker"
    key = keys.Ed25519PrivateKey.generate()
    pem = _write_pem(_pem(worker / DEMO_KEY_DIR), key)
    pem.chmod(0o600)
    keys.key_dir(worker).mkdir()
    _role(worker).write_text(_record(key, demo=True), "ascii")
    with pytest.raises(seal_keys.KeyUnavailable) as raised:
        seal_keys.resolve_signer(f"file:{pem}", home=tmp_path / "seal")
    assert raised.value.code == "key_role_conflict"


# 6. P2: the key is read from, and its public half written to, the held slot.


@_POSIX
@_FDS
def test_a_slot_replaced_before_the_key_is_read_yields_the_held_slots_key(
    tmp_path: Path, monkeypatch
):
    home = tmp_path / "home"
    held = load_or_create_private_key(home)
    slot, moved = keys.key_dir(home), home / "keys2"
    real_hold = keys._hold_dir

    def hold_then_replace(stack, directory):
        fd = real_hold(stack, directory)
        if not moved.exists():
            slot.rename(moved)
            _write_pem(_pem(home), keys.Ed25519PrivateKey.generate())
        return fd

    monkeypatch.setattr(_key_files, "_hold_dir", hold_then_replace)
    loaded = load_or_create_private_key(home, demo=False)
    assert _hex(loaded) == _hex(held)


@_POSIX
@_FDS
def test_a_slot_renamed_during_first_use_gets_its_public_half(
    tmp_path: Path, monkeypatch
):
    home = tmp_path / "home"
    load_or_create_private_key(home)
    slot, moved = keys.key_dir(home), home / "keys2"
    (slot / "ed25519.pub").unlink()
    real_bind = keys.bind_key_role

    def bind_then_rename(*args, **kwargs):
        real_bind(*args, **kwargs)
        slot.rename(moved)
        slot.mkdir()

    monkeypatch.setattr(keys, "bind_key_role", bind_then_rename)
    load_or_create_private_key(home, demo=False)
    assert (moved / "ed25519.pub").exists()
    assert not (slot / "ed25519.pub").exists()


# 7. P2: a record renamed into place is registered before its lock is let go.


@_POSIX
def test_a_record_renamed_into_place_is_registered_before_the_lock_is_released(
    tmp_path: Path, monkeypatch
):
    def no_link(*a, **k):
        raise OSError(errno.ENOTSUP, "hard links unsupported")

    real_release = keys._release_owned_dir

    def release(lock_dir, token, **kwargs):
        real_release(lock_dir, token, **kwargs)
        if lock_dir.name.endswith(".publish.lock"):
            raise OSError(errno.EIO, "lock release failed", str(lock_dir))

    monkeypatch.setattr(_key_files, "_LINK_AT", False)
    monkeypatch.setattr(keys.os, "link", no_link)
    monkeypatch.setattr(_key_lock, "_release_owned_dir", release)
    created: list[tuple[Path, int | None]] = []
    path = tmp_path / "ed25519.role.json"
    with pytest.raises(OSError):
        keys._publish_role_record(
            path, keys.Ed25519PrivateKey.generate(), demo=False, created=created
        )
    assert path.exists()
    assert created == [(path, None)]
