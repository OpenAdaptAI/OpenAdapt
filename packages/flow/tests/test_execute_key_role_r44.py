"""Codex R44: a configured Seal key records its machine role before it
signs; a legacy record in another case, and a directory that fails to list,
never hide a conflict; a hard-linked key is refused on Windows too; a role
lock that fails for any reason but a read-only directory fails the bind; a
slot moved into another home still contends on its own lock, taken and
released through the directory held open; a configured key file checks the
other slot through the directories it was read from; a held slot is kept
when its parent cannot be opened; and a key is published by a non-replacing
rename, so a crash never strands a second link to it."""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from openadapt_flow import offline_seal, seal_keys  # noqa: E402
from openadapt_flow.execute import _key_files, _key_lock, _key_roles, keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    DEMO_KEY_DIR,
    load_or_create_private_key,
)

from .test_execute_key_role_r35 import _role  # noqa: E402
from .test_execute_key_role_r38 import _hex, _pem, _write_pem  # noqa: E402
from .test_execute_key_role_r41 import _linked_home  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_FDS = pytest.mark.skipif(not keys._LINK_AT, reason="needs directory descriptors")


def _record(key: keys.Ed25519PrivateKey, *, demo: bool) -> str:
    return json.dumps({"public_key_hex": _hex(key), "demo": demo})


def _pem_bytes(key: keys.Ed25519PrivateKey) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


# 1. P1: a configured signer records its machine role on first use.


class _Keyring:
    def __init__(self, pem: str) -> None:
        self.pem = pem

    def get_password(self, service: str, name: str) -> str:
        return self.pem


@_POSIX
@pytest.mark.parametrize("source", ["file", "keychain"])
def test_a_configured_signer_is_bound_before_the_demo_slot_takes_it(
    tmp_path: Path, monkeypatch, source: str
):
    key = keys.Ed25519PrivateKey.generate()
    home = tmp_path / "seal"
    if source == "file":
        pem = _write_pem(tmp_path / "vault" / "seal.pem", key)
        pem.chmod(0o600)
        spec = f"file:{pem}"
    else:
        keyring = _Keyring(_pem_bytes(key).decode("ascii"))
        monkeypatch.setattr(seal_keys, "_keyring", lambda: keyring)
        spec = "keychain:site"
    signer = seal_keys.resolve_signer(spec, home=home)
    assert signer.public_raw() == keys._public_raw(key)
    # The same key copied into the Seal home's demo slot afterwards.
    _write_pem(_pem(home / DEMO_KEY_DIR), key)
    with pytest.raises(ValueError):
        offline_seal.demo_signer_for(home)
    assert not _role(home / DEMO_KEY_DIR).exists()
    seal_keys.resolve_signer(spec, home=home)  # still the machine key


# 2. P1: a legacy record in another case, or a failed listing, is no gap.


@_POSIX
def test_a_legacy_record_with_an_upper_case_suffix_is_still_read(tmp_path: Path):
    key = keys.Ed25519PrivateKey.generate()
    pem = _write_pem(tmp_path / "vault" / "new.pem", key)
    (pem.parent / "old.pem.ROLE.JSON").write_text(_record(key, demo=True), "ascii")
    home = _linked_home(tmp_path / "home", pem)
    with pytest.raises(ValueError):
        load_or_create_private_key(home, demo=False)
    assert not _role(home).exists()


@_POSIX
def test_a_directory_that_fails_to_list_refuses_the_key(tmp_path: Path, monkeypatch):
    key = keys.Ed25519PrivateKey.generate()
    pem = _write_pem(tmp_path / "vault" / "new.pem", key)
    (pem.parent / "old.pem.role.json").write_text(_record(key, demo=True), "ascii")
    home = _linked_home(tmp_path / "home", pem)
    vault = os.stat(pem.parent)
    real_listdir = os.listdir

    def listdir(path=".", *a, **k):
        try:
            st = os.fstat(path) if isinstance(path, int) else os.stat(path)
        except OSError:
            return real_listdir(path, *a, **k)
        if (st.st_dev, st.st_ino) == (vault.st_dev, vault.st_ino):
            raise OSError(errno.EIO, "I/O error", str(path))
        return real_listdir(path, *a, **k)

    monkeypatch.setattr(keys.os, "listdir", listdir)
    with pytest.raises((OSError, ValueError)):
        load_or_create_private_key(home, demo=False)
    monkeypatch.undo()
    assert not _role(home).exists()


# 3. P1: a hard-linked key is refused on Windows too.


@_POSIX
def test_a_hard_linked_key_is_refused_on_windows(tmp_path: Path, monkeypatch):
    key = keys.Ed25519PrivateKey.generate()
    pem = _write_pem(tmp_path / "vault" / "seal.pem", key)
    pem.chmod(0o600)
    real_fstat = os.fstat

    def fstat(fd: int) -> os.stat_result:
        st = real_fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return st
        return os.stat_result((*st[:3], 2, *st[4:10]))

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(keys.os, "fstat", fstat)
    with keys.PinnedKeyDir(pem.parent) as pinned:
        with pytest.raises(keys.HardLinkedKey):
            pinned.read_key(pem.name)
    with pytest.raises(seal_keys.KeyUnavailable) as raised:
        seal_keys.resolve_signer(f"file:{pem}", home=tmp_path / "seal")
    assert raised.value.code == "key_role_conflict"


# 4. P1: a role lock that fails with EIO fails the bind.


@_POSIX
def test_a_role_lock_that_fails_with_eio_fails_the_bind(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    load_or_create_private_key(home, demo=False)  # every record is there
    real_acquire = keys._acquire_owned_dir

    def acquire(lock_dir, *a, **k):
        if lock_dir.name == keys._ROLE_LOCK_NAME:
            raise OSError(errno.EIO, "I/O error", str(lock_dir))
        return real_acquire(lock_dir, *a, **k)

    monkeypatch.setattr(_key_lock, "_acquire_owned_dir", acquire)
    with pytest.raises(OSError) as raised:
        load_or_create_private_key(home, demo=False)
    assert raised.value.errno == errno.EIO


# 5. P1: a slot moved into another home still contends on its own lock.


@_POSIX
@_FDS
def test_a_slot_moved_into_another_home_still_contends_on_its_lock(
    tmp_path: Path, monkeypatch
):
    home1, home2 = tmp_path / "home1", tmp_path / "home2"
    load_or_create_private_key(home1)  # a key, no role yet
    home2.mkdir()
    paused, go = threading.Event(), threading.Event()
    real_publish = keys._publish_role_record

    def publish(*a, **k):
        if not paused.is_set():
            paused.set()
            assert go.wait(30)
        return real_publish(*a, **k)

    monkeypatch.setattr(_key_roles, "_publish_role_record", publish)
    first: list[BaseException] = []
    second: list[BaseException] = []

    def bind(home: Path, demo: bool, errors: list[BaseException]) -> None:
        try:
            load_or_create_private_key(home, demo=demo)
        except BaseException as exc:
            errors.append(exc)

    one = threading.Thread(target=bind, args=(home1, False, first))
    one.start()
    assert paused.wait(30)
    keys.key_dir(home1).rename(keys.key_dir(home2))
    two = threading.Thread(target=bind, args=(home2, True, second))
    two.start()
    two.join(0.5)
    blocked = two.is_alive()
    go.set()
    one.join(30)
    two.join(30)
    assert blocked  # the moved slot's lock is still held
    assert first == []
    assert len(second) == 1 and isinstance(second[0], ValueError)
    record = json.loads((keys.key_dir(home2) / "ed25519.role.json").read_text())
    assert record["demo"] is False


@_POSIX
@_FDS
def test_a_lock_given_by_path_and_by_descriptor_keeps_the_descriptor(
    tmp_path: Path, monkeypatch
):
    directory = tmp_path / "dir"
    directory.mkdir()
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    seen: list[int | None] = []
    real_held = keys._held_role_lock

    def held(home, dir_fd):
        seen.append(dir_fd)
        return real_held(home, dir_fd)

    monkeypatch.setattr(keys, "_held_role_lock", held)
    try:
        with keys._role_locks([(directory, None), (directory, fd)]):
            pass
    finally:
        os.close(fd)
    assert seen == [fd]


# 6. P2: a lock is taken and released through the directory held open.


@_POSIX
@_FDS
def test_a_held_role_lock_moves_with_its_directory_and_is_released_there(
    tmp_path: Path,
):
    directory, moved = tmp_path / "dir", tmp_path / "moved"
    directory.mkdir()
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    entered = threading.Event()
    try:
        with keys._held_role_lock(directory, fd):
            directory.rename(moved)

            def contend() -> None:
                other = os.open(moved, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    with keys._held_role_lock(moved, other):
                        entered.set()
                finally:
                    os.close(other)

            waiter = threading.Thread(target=contend)
            waiter.start()
            assert not entered.wait(0.5)  # still held after the rename
        waiter.join(30)
        assert entered.is_set()
    finally:
        os.close(fd)
    assert not (moved / keys._ROLE_LOCK_NAME).exists()
    assert not directory.exists()


# 7. P1: a configured key file checks the other slot through held directories.


@_POSIX
@_FDS
def test_a_file_signer_checks_the_machine_slot_it_was_read_beside(
    tmp_path: Path, monkeypatch
):
    worker, moved = tmp_path / "worker", tmp_path / "moved"
    key = keys.Ed25519PrivateKey.generate()
    pem = _write_pem(keys.key_dir(worker / DEMO_KEY_DIR) / "seal.pem", key)
    pem.chmod(0o600)
    keys.key_dir(worker).mkdir()
    _role(worker).write_text(_record(key, demo=True), "ascii")
    real_read = keys.PinnedKeyDir.read_key

    def read_then_replace(self, name, **kwargs):
        data = real_read(self, name, **kwargs)
        if not moved.exists():
            worker.rename(moved)
            _write_pem(keys.key_dir(worker / DEMO_KEY_DIR) / "seal.pem", key)
            keys.key_dir(worker).mkdir()
        return data

    monkeypatch.setattr(keys.PinnedKeyDir, "read_key", read_then_replace)
    with pytest.raises(seal_keys.KeyUnavailable) as raised:
        seal_keys.resolve_signer(f"file:{pem}", home=tmp_path / "seal")
    assert raised.value.code == "key_role_conflict"


# 8. P1: a held slot is kept when its parent cannot be opened.


@_POSIX
@_FDS
def test_a_held_slot_is_kept_when_its_parent_cannot_be_opened(
    tmp_path: Path, monkeypatch
):
    home = tmp_path / "home"
    key = load_or_create_private_key(home)
    slot = keys.key_dir(home)
    real_open_dir = keys._open_dir

    def open_dir(name, *, dir_fd=None):
        if str(name) == "..":
            raise PermissionError(errno.EACCES, "denied", "..")
        return real_open_dir(name, dir_fd=dir_fd)

    monkeypatch.setattr(_key_files, "_open_dir", open_dir)
    fd = os.open(slot, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with keys.PinnedKeyDir(slot, dir_fd=fd) as pinned:
            assert pinned.dir_fd is not None
            assert os.path.samestat(os.fstat(pinned.dir_fd), os.fstat(fd))
            data, _ = pinned.read_key(keys._KEY_NAME)
    finally:
        os.close(fd)
    assert data == (slot / keys._KEY_NAME).read_bytes()
    assert _hex(load_or_create_private_key(home, demo=False)) == _hex(key)


# 9. P2: a key is published by rename, and a crash's staging link is cleared.


@_POSIX
def test_a_key_is_published_without_a_second_link(tmp_path: Path, monkeypatch):
    def no_link(*a, **k):
        raise AssertionError("published by hard link")

    monkeypatch.setattr(keys.os, "link", no_link)
    final = tmp_path / "ed25519.pem"
    assert keys._publish_exclusive(final, b"key", mode=0o600)
    assert final.read_bytes() == b"key"
    assert os.stat(final).st_nlink == 1
    assert not keys._publish_exclusive(final, b"other", mode=0o600)
    assert final.read_bytes() == b"key"


@_POSIX
def test_a_dead_publishers_staging_link_is_cleared_on_restart(tmp_path: Path):
    home = tmp_path / "home"
    key = load_or_create_private_key(home)
    slot = keys.key_dir(home)
    staging = slot / f"ed25519.pem.{_dead_pid()}.{threading.get_ident()}.tmp"
    os.link(slot / "ed25519.pem", staging)
    assert _hex(load_or_create_private_key(home, demo=False)) == _hex(key)
    assert not staging.exists()
    assert os.stat(slot / "ed25519.pem").st_nlink == 1


@_POSIX
def test_a_live_or_unrelated_second_link_is_still_refused(tmp_path: Path):
    home = tmp_path / "home"
    load_or_create_private_key(home)
    slot = keys.key_dir(home)
    live = slot / f"ed25519.pem.{os.getpid()}.1.tmp"
    os.link(slot / "ed25519.pem", live)
    with pytest.raises(ValueError):
        load_or_create_private_key(home, demo=False)
    assert live.exists()
    live.unlink()
    elsewhere = tmp_path / "copy.pem"
    os.link(slot / "ed25519.pem", elsewhere)
    with pytest.raises(ValueError):
        load_or_create_private_key(home, demo=False)
    assert elsewhere.exists()
