"""Codex R45: a configured Seal key is refused when the Seal home cannot
record its machine role; two held directories are two publication targets
however they are named; a role lock that cannot be inspected is held, never
read-only; every checked slot is locked through a descriptor held from before
the locks until after their release; a held parent is used when the
grandparent cannot be opened; only a missing or search-only directory lists
nothing; a legacy synthetic marker that cannot be looked at is never "not
synthetic"; a lock whose last step fails leaves nothing behind; and a dead
publisher's staging link is cleared beside the key file a symlink names."""

from __future__ import annotations

import errno
import json
import os
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from openadapt_flow import offline_seal, seal_keys  # noqa: E402
from openadapt_flow.execute import _key_files, _key_roles, keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    DEMO_KEY_DIR,
    load_or_create_private_key,
)

from .test_execute_key_role_r38 import _hex, _write_pem  # noqa: E402
from .test_execute_key_role_r44 import _dead_pid, _record  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_PERMS = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions"
)
_FDS = pytest.mark.skipif(not keys._LINK_AT, reason="needs directory descriptors")


def _same_dir(path: int | str | os.PathLike[str], directory: Path) -> bool:
    try:
        st = os.fstat(path) if isinstance(path, int) else os.stat(path)
    except (OSError, TypeError):
        return False
    return os.path.samestat(st, os.stat(directory))


# 1. P1: a read-only Seal home that lacks the machine record refuses the key.


@_PERMS
@pytest.mark.parametrize("layout", ["no_keys_dir", "read_only_keys_dir"])
def test_a_read_only_seal_home_without_the_record_refuses_the_key(
    tmp_path: Path, layout: str
):
    key = keys.Ed25519PrivateKey.generate()
    pem = _write_pem(tmp_path / "vault" / "seal.pem", key)
    pem.chmod(0o600)
    home = tmp_path / "seal"
    locked = home
    if layout == "read_only_keys_dir":
        keys.key_dir(home).mkdir(parents=True)
        locked = keys.key_dir(home)
    else:
        home.mkdir()
    locked.chmod(0o555)
    try:
        with pytest.raises(seal_keys.KeyUnavailable):
            seal_keys.resolve_signer(f"file:{pem}", home=home)
    finally:
        locked.chmod(0o755)
    record = keys._key_record_name(key)
    assert not (pem.parent / record).exists()
    assert not (keys.key_dir(home) / record).exists()


@_PERMS
def test_a_read_only_seal_home_with_the_record_still_signs(tmp_path: Path):
    key = keys.Ed25519PrivateKey.generate()
    pem = _write_pem(tmp_path / "vault" / "seal.pem", key)
    pem.chmod(0o600)
    home = tmp_path / "seal"
    seal_keys.resolve_signer(f"file:{pem}", home=home)  # binds it once
    record = keys.key_dir(home) / keys._key_record_name(key)
    assert json.loads(record.read_text())["demo"] is False
    keys.key_dir(home).chmod(0o555)
    try:
        signer = seal_keys.resolve_signer(f"file:{pem}", home=home)
    finally:
        keys.key_dir(home).chmod(0o755)
    assert signer.public_raw() == keys._public_raw(key)


# 2. P1: two held directories are two targets, whatever their paths say.


@_POSIX
@_FDS
def test_a_held_key_dir_replaced_by_name_still_gets_its_record(tmp_path: Path):
    key = keys.Ed25519PrivateKey.generate()
    home = tmp_path / "home"
    held = _write_pem(keys.key_dir(home) / "seal.pem", key).parent
    moved = home / "moved"
    with keys.PinnedKeyDir(held) as pinned:
        pinned.key_name = "seal.pem"
        held.rename(moved)
        held.mkdir()
        keys.bind_machine_role(key.public_key(), home=home, pinned=pinned)
    record = keys._key_record_name(key)
    assert json.loads((moved / record).read_text())["demo"] is False
    assert json.loads((held / record).read_text())["demo"] is False


# 3. P1: a lock that exists but cannot be listed is a held lock.


@_POSIX
def test_an_unreadable_existing_role_lock_is_held_not_read_only(
    tmp_path: Path, monkeypatch
):
    directory = tmp_path / "dir"
    directory.mkdir()
    lock = directory / keys._ROLE_LOCK_NAME
    denied = threading.Event()
    real_listdir = os.listdir

    def listdir(path=".", *a, **k):
        if denied.is_set() and _same_dir(path, lock):
            raise PermissionError(errno.EACCES, "denied", str(path))
        return real_listdir(path, *a, **k)

    monkeypatch.setattr(keys.os, "listdir", listdir)
    entered = threading.Event()
    errors: list[BaseException] = []

    def contend() -> None:
        try:
            with keys._role_locks([(directory, None)]):
                entered.set()
        except BaseException as exc:
            errors.append(exc)

    with keys._role_locks([(directory, None)]):
        denied.set()
        waiter = threading.Thread(target=contend)
        waiter.start()
        assert not entered.wait(0.5), errors  # still held by us
        denied.clear()
    waiter.join(30)
    assert errors == []
    assert entered.is_set()


@_PERMS
def test_a_directory_where_no_lock_can_be_made_is_still_read_only(tmp_path: Path):
    directory = tmp_path / "dir"
    directory.mkdir()
    directory.chmod(0o555)
    try:
        with keys._role_locks([(directory, None)]):
            pass
    finally:
        directory.chmod(0o755)
    assert not (directory / keys._ROLE_LOCK_NAME).exists()


# 4. P1: a checked slot is locked through a descriptor held until release.


@_POSIX
@_FDS
def test_a_checked_slot_moved_during_publication_keeps_no_lock(
    tmp_path: Path, monkeypatch
):
    home = tmp_path / "home"
    load_or_create_private_key(home)  # a key, no role yet
    demo_slot = keys.key_dir(home / DEMO_KEY_DIR)
    demo_slot.mkdir(parents=True)
    moved = home / DEMO_KEY_DIR / "moved"
    real_publish = keys._publish_role_record

    def publish(*a, **k):
        if not moved.exists():
            demo_slot.rename(moved)
            demo_slot.mkdir()
        return real_publish(*a, **k)

    monkeypatch.setattr(_key_roles, "_publish_role_record", publish)
    load_or_create_private_key(home, demo=False)
    assert moved.exists()
    assert not (moved / keys._ROLE_LOCK_NAME).exists()
    assert not (demo_slot / keys._ROLE_LOCK_NAME).exists()


# 5. P1: a held parent is used when the grandparent cannot be opened.


@_POSIX
@_FDS
def test_a_held_parent_finds_the_demo_slot_without_its_grandparent(
    tmp_path: Path, monkeypatch
):
    worker, moved = tmp_path / "worker", tmp_path / "moved"
    key = keys.Ed25519PrivateKey.generate()
    slot = _write_pem(keys.key_dir(worker) / "seal.pem", key).parent
    demo_slot = keys.key_dir(worker / DEMO_KEY_DIR)
    demo_slot.mkdir(parents=True)
    (demo_slot / "ed25519.role.json").write_text(_record(key, demo=True), "ascii")
    real_open_dir = keys._open_dir

    def open_dir(name, *, dir_fd=None):
        if str(name) == ".." and dir_fd is not None and _same_dir(dir_fd, worker):
            raise PermissionError(errno.EACCES, "denied", "..")
        return real_open_dir(name, dir_fd=dir_fd)

    monkeypatch.setattr(_key_files, "_open_dir", open_dir)
    with keys.PinnedKeyDir(slot) as pinned:
        assert pinned.fds is not None and len(pinned.fds) == 2
        worker.rename(moved)
        with pytest.raises(ValueError):
            pinned.check_siblings(key, demo=False)


# 6. P1: only a missing or search-only directory lists nothing.


@_POSIX
@pytest.mark.parametrize("code", [errno.EPERM, errno.ENOTDIR, errno.EIO])
def test_a_listing_that_fails_otherwise_refuses(tmp_path: Path, monkeypatch, code):
    directory = tmp_path / "dir"
    directory.mkdir()
    real_listdir = os.listdir

    def listdir(path=".", *a, **k):
        if _same_dir(path, directory):
            raise OSError(code, os.strerror(code), str(path))
        return real_listdir(path, *a, **k)

    monkeypatch.setattr(keys.os, "listdir", listdir)
    with pytest.raises(ValueError):
        keys._list_records(directory, None)


@_POSIX
def test_a_missing_or_unlistable_directory_lists_nothing(tmp_path: Path, monkeypatch):
    assert keys._list_records(tmp_path / "absent", None) == []
    directory = tmp_path / "dir"
    directory.mkdir()
    real_listdir = os.listdir

    def listdir(path=".", *a, **k):
        if _same_dir(path, directory):
            raise PermissionError(errno.EACCES, "denied", str(path))
        return real_listdir(path, *a, **k)

    monkeypatch.setattr(keys.os, "listdir", listdir)
    assert keys._list_records(directory, None) == []


# 7. P1: a legacy synthetic marker that cannot be looked at is not "absent".


@_POSIX
@pytest.mark.parametrize("code", [errno.EIO, errno.EACCES])
def test_a_legacy_marker_that_cannot_be_looked_at_is_unreadable(
    tmp_path: Path, monkeypatch, code
):
    run = tmp_path / "run"
    run.mkdir()
    marker = run / offline_seal.LEGACY_SYNTHETIC_MARKER
    marker.write_text("", "ascii")
    assert offline_seal.run_is_synthetic(run) is True
    real_lstat = os.lstat

    def lstat(path, *a, **k):
        if os.fspath(path) == os.fspath(marker):
            raise OSError(code, os.strerror(code), str(path))
        return real_lstat(path, *a, **k)

    monkeypatch.setattr(offline_seal.os, "lstat", lstat)
    with pytest.raises(offline_seal.ManifestUnreadable):
        offline_seal.run_is_synthetic(run)


@_POSIX
def test_no_legacy_marker_is_still_not_synthetic(tmp_path: Path):
    run = tmp_path / "run"
    run.mkdir()
    assert offline_seal.run_is_synthetic(run) is False
    (run / offline_seal.LEGACY_SYNTHETIC_MARKER).symlink_to(tmp_path / "nothing")
    assert offline_seal.run_is_synthetic(run) is True  # a dangling link counts


# 8. P2: a lock whose final step fails leaves nothing behind.


@_POSIX
def test_a_lock_whose_final_chmod_fails_is_removed(tmp_path: Path, monkeypatch):
    lock_dir = tmp_path / "x.lock"
    real_chmod = keys._Lock.chmod

    def chmod(self, mode: int) -> None:
        if mode == 0o500:
            raise OSError(errno.EIO, "I/O error", str(self.path))
        real_chmod(self, mode)

    monkeypatch.setattr(keys._Lock, "chmod", chmod)
    with pytest.raises(OSError) as raised:
        keys._acquire_owned_dir(lock_dir)
    assert raised.value.errno == errno.EIO
    assert not lock_dir.exists()
    monkeypatch.undo()
    token = keys._acquire_owned_dir(lock_dir)  # nothing blocks the next caller
    assert token is not None
    keys._release_owned_dir(lock_dir, token)
    assert not lock_dir.exists()


# 9. P2: a dead publisher's staging link is cleared beside the linked key.


@_POSIX
def test_a_dead_staging_link_is_cleared_through_a_symlinked_key(tmp_path: Path):
    source = tmp_path / "source"
    key = load_or_create_private_key(source)
    pem = keys.key_dir(source) / "ed25519.pem"
    staging = pem.with_name(f"ed25519.pem.{_dead_pid()}.{threading.get_ident()}.tmp")
    os.link(pem, staging)
    home = tmp_path / "home"
    keys.key_dir(home).mkdir(parents=True)
    (keys.key_dir(home) / "ed25519.pem").symlink_to(pem)
    assert _hex(load_or_create_private_key(home)) == _hex(key)
    assert not staging.exists()
    assert os.stat(pem).st_nlink == 1
