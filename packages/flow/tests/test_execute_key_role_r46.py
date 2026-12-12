"""Codex R46: a supplied slot descriptor survives to publication; a checked
slot is validated through the descriptor its lock was taken in; a directory
whose lock cannot be made is never written; a legacy lock whose PID cannot
be read is held, never aged out; a stat that fails otherwise than "absent"
refuses a sibling check; a held directory lists unless it was opened
search-only; a synthetic marker that is not plainly absent is never "not
synthetic"; a lock whose setup fails after ``mkdir`` leaves nothing behind
and is never contention; and staging recovery scans the directory it
locked."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from openadapt_flow import offline_seal  # noqa: E402
from openadapt_flow.execute import _key_files, keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    DEMO_KEY_DIR,
    load_or_create_private_key,
)

from .test_execute_key_role_r38 import _write_pem  # noqa: E402
from .test_execute_key_role_r44 import _dead_pid, _record  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_FDS = pytest.mark.skipif(not keys._LINK_AT, reason="needs directory descriptors")


def _role(directory: Path) -> object:
    return json.loads((directory / keys._ROLE_NAME).read_text())["demo"]


# 1. P1: a supplied slot descriptor is kept, not replaced by the PEM target's.


@_POSIX
@_FDS
def test_a_supplied_slot_fd_survives_a_replacement_pem_target(tmp_path: Path):
    home = tmp_path / "home"
    key = load_or_create_private_key(home)  # a key, no role yet
    slot, moved = keys.key_dir(home), home / "moved"
    slot_fd = os.open(slot, os.O_RDONLY | os.O_DIRECTORY)
    try:
        slot.rename(moved)
        slot.mkdir()
        with keys.PinnedKeyDir(slot) as pinned:
            keys.bind_key_role(home, key, demo=False, pinned=pinned, slot_fd=slot_fd)
    finally:
        os.close(slot_fd)
    assert _role(moved) is False  # the slot held open
    assert _role(slot) is False  # the key file's directory


# 2. P1: a checked slot is validated through the descriptor it was locked in.


@_POSIX
@_FDS
def test_a_checked_slot_replaced_after_locking_is_still_checked(
    tmp_path: Path, monkeypatch
):
    home = tmp_path / "home"
    key = load_or_create_private_key(home)
    demo_slot = keys.key_dir(home / DEMO_KEY_DIR)
    demo_slot.mkdir(parents=True)
    (demo_slot / keys._ROLE_NAME).write_text(_record(key, demo=True), "ascii")
    moved = home / DEMO_KEY_DIR / "moved"
    real_locks = keys._role_locks

    @contextlib.contextmanager
    def locks(homes):
        with real_locks(homes) as held:
            if not moved.exists():
                demo_slot.rename(moved)
                demo_slot.mkdir()
            yield held

    monkeypatch.setattr(keys, "_role_locks", locks)
    with pytest.raises(ValueError):
        load_or_create_private_key(home, demo=False)
    assert moved.exists()
    assert not (keys.key_dir(home) / keys._ROLE_NAME).exists()


# 3. P1: a directory whose lock cannot be made is never written.


@_POSIX
def test_a_denied_lock_mkdir_publishes_no_record(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    load_or_create_private_key(home)  # a key, no role yet
    real_mkdir = os.mkdir

    def mkdir(path, *a, **k):
        # The lock is made as a staging directory beside it, named for it.
        if os.path.basename(os.fspath(path)).startswith(keys._ROLE_LOCK_NAME):
            raise PermissionError(errno.EACCES, "add_subdirectory denied", path)
        return real_mkdir(path, *a, **k)

    monkeypatch.setattr(keys.os, "mkdir", mkdir)
    with pytest.raises((PermissionError, ValueError)):
        load_or_create_private_key(home, demo=False)
    assert not (keys.key_dir(home) / keys._ROLE_NAME).exists()


@_POSIX
def test_a_denied_lock_mkdir_still_reads_an_existing_record(
    tmp_path: Path, monkeypatch
):
    home = tmp_path / "home"
    key = load_or_create_private_key(home, demo=False)  # bound once
    real_mkdir = os.mkdir

    def mkdir(path, *a, **k):
        if os.fspath(path).endswith(keys._ROLE_LOCK_NAME):
            raise PermissionError(errno.EACCES, "add_subdirectory denied", path)
        return real_mkdir(path, *a, **k)

    monkeypatch.setattr(keys.os, "mkdir", mkdir)
    again = load_or_create_private_key(home, demo=False)
    assert keys._public_raw(again) == keys._public_raw(key)


# 4. P1: a legacy lock whose PID cannot be read is held, never aged out.


@_POSIX
@pytest.mark.parametrize("name", ["pid", "pid.tmp"])
def test_an_unreadable_legacy_pid_is_never_aged_out(
    tmp_path: Path, monkeypatch, name: str
):
    lock_dir = tmp_path / "x.lock"
    lock_dir.mkdir()
    (lock_dir / name).write_text(str(os.getpid()), "ascii")
    old = time.time() - 10 * keys._STALE_PUBLISH_LOCK_S
    os.utime(lock_dir, (old, old))
    real_read = keys._read_regular_bytes

    def read(path, *, dir_fd=None):
        if os.fspath(path) in ("pid", "pid.tmp") or str(path).endswith(
            ("/pid", "/pid.tmp")
        ):
            raise PermissionError(errno.EACCES, "denied", str(path))
        return real_read(path, dir_fd=dir_fd)

    monkeypatch.setattr(_key_files, "_read_regular_bytes", read)
    assert keys._break_stale_lock(lock_dir) is True  # held, as far as known
    assert (lock_dir / name).exists()


# 5. P1: a stat that fails otherwise than "absent" refuses a sibling check.


@_POSIX
@_FDS
@pytest.mark.parametrize("code", [errno.EIO, errno.EACCES])
def test_an_indeterminate_slot_identity_refuses_the_sibling_check(
    tmp_path: Path, monkeypatch, code: int
):
    worker = tmp_path / "worker"
    key = keys.Ed25519PrivateKey.generate()
    slot = _write_pem(keys.key_dir(worker) / "seal.pem", key).parent
    demo_slot = keys.key_dir(worker / DEMO_KEY_DIR)
    demo_slot.mkdir(parents=True)
    (demo_slot / keys._ROLE_NAME).write_text(_record(key, demo=True), "ascii")
    real_stat = os.stat

    def stat(path, *a, dir_fd=None, **k):
        if dir_fd is not None and os.fspath(path) == "keys":
            raise OSError(code, os.strerror(code), "keys")
        return real_stat(path, *a, dir_fd=dir_fd, **k)

    with keys.PinnedKeyDir(slot) as pinned:
        monkeypatch.setattr(keys.os, "stat", stat)
        with pytest.raises((ValueError, OSError)):
            pinned.check_siblings(key, demo=False)


# 6. P1: a held directory lists unless it was opened search-only.


@_POSIX
@_FDS
def test_a_failed_access_probe_never_hides_a_listing(tmp_path: Path, monkeypatch):
    directory = tmp_path / "dir"
    directory.mkdir()
    (directory / "a.role.json").write_text("{}", "ascii")
    monkeypatch.setattr(keys.os, "access", lambda *a, **k: False)
    with keys.PinnedKeyDir(directory) as pinned:
        assert pinned.dir_fd is not None
        assert keys._list_records(directory, pinned.dir_fd) == ["a.role.json"]
        assert pinned.search_only[0] is False


@_POSIX
@_FDS
@pytest.mark.parametrize("code", [errno.EPERM, errno.EIO])
def test_a_held_directory_that_fails_to_list_refuses(
    tmp_path: Path, monkeypatch, code: int
):
    directory = tmp_path / "dir"
    directory.mkdir()
    monkeypatch.setattr(keys.os, "access", lambda *a, **k: False)
    real_listdir = os.listdir

    def listdir(path=".", *a, **k):
        if isinstance(path, int):
            raise OSError(code, os.strerror(code))
        return real_listdir(path, *a, **k)

    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        monkeypatch.setattr(keys.os, "listdir", listdir)
        with pytest.raises(ValueError):
            keys._list_records(directory, fd)
        assert keys._list_records(directory, fd, search_only=True) == []
    finally:
        os.close(fd)


# 7. P1: a synthetic marker that is not plainly absent is never "not synthetic".


@_POSIX
def test_a_run_path_that_is_a_file_is_unreadable(tmp_path: Path):
    run = tmp_path / "run"
    run.write_text("not a run folder", "ascii")
    with pytest.raises(offline_seal.ManifestUnreadable):
        offline_seal.run_is_synthetic(run)


@_POSIX
@pytest.mark.parametrize("layout", ["dangling", "directory", "unreadable"])
def test_a_reward_marker_that_is_not_absent_refuses_the_bundle(
    tmp_path: Path, monkeypatch, layout: str
):
    from openadapt_flow.execute.keys import fingerprint_of
    from openadapt_flow.reward import models
    from openadapt_flow.reward.bundle import write_bundle
    from openadapt_flow.reward.models import SYNTHETIC_APP_FILE, RewardBundle

    key = load_or_create_private_key(tmp_path / "reward")
    contract = tmp_path / "contract"
    write_bundle(
        contract,
        contract_id="reward_contract_r46_marker",
        oracle={"kind": "screen_dump", "path": str(tmp_path / "screen.txt")},
        channel="ocr",
        key=key,
        issuer_key_id="self_signed:" + fingerprint_of(key.public_key()),
        certify=False,
        environment_id="environment_independent",
    )
    assert RewardBundle.load(contract).synthetic_app is False
    marker = contract / SYNTHETIC_APP_FILE
    if layout == "dangling":
        marker.symlink_to(tmp_path / "nothing")
    elif layout == "directory":
        marker.mkdir()
    else:
        marker.write_text('{"synthetic_app": true}', "utf-8")
        real_stat = os.stat

        def stat(path, *a, **k):
            if os.fspath(path).endswith(SYNTHETIC_APP_FILE):
                raise OSError(errno.EIO, "I/O error", os.fspath(path))
            return real_stat(path, *a, **k)

        monkeypatch.setattr(models.os, "stat", stat)
        monkeypatch.setattr(models.os, "lstat", stat)
    with pytest.raises(ValueError):
        RewardBundle.load(contract)


@_POSIX
def test_a_reward_marker_linked_to_a_file_is_synthetic(tmp_path: Path):
    from openadapt_flow.execute.keys import fingerprint_of
    from openadapt_flow.reward.bundle import write_bundle
    from openadapt_flow.reward.models import SYNTHETIC_APP_FILE, RewardBundle

    key = load_or_create_private_key(tmp_path / "reward")
    contract = tmp_path / "contract"
    write_bundle(
        contract,
        contract_id="reward_contract_r46_linked",
        oracle={"kind": "screen_dump", "path": str(tmp_path / "screen.txt")},
        channel="ocr",
        key=key,
        issuer_key_id="self_signed:" + fingerprint_of(key.public_key()),
        certify=False,
        environment_id="environment_independent",
    )
    target = tmp_path / "marker.json"
    target.write_text('{"synthetic_app": true}', "utf-8")
    (contract / SYNTHETIC_APP_FILE).symlink_to(target)
    assert RewardBundle.load(contract).synthetic_app is True


# 8. P2: a lock whose setup fails after mkdir leaves nothing behind.


@_POSIX
def test_a_lock_whose_owner_file_fails_is_removed(tmp_path: Path, monkeypatch):
    lock_dir = tmp_path / "x.lock"
    real_touch = keys._Lock.touch

    def touch(self, name: str) -> None:
        if name.startswith(keys._OWNER_PREFIX):
            raise OSError(errno.ENOSPC, "No space left on device", name)
        real_touch(self, name)

    monkeypatch.setattr(keys._Lock, "touch", touch)
    with pytest.raises(OSError) as raised:
        keys._acquire_owned_dir(lock_dir)
    assert raised.value.errno == errno.ENOSPC
    assert not lock_dir.exists()


@_POSIX
def test_a_lock_whose_placeholder_fails_raises_not_contends(
    tmp_path: Path, monkeypatch
):
    lock_dir = tmp_path / "x.lock"

    def make_placeholder(self, name: str) -> None:
        raise OSError(errno.EIO, "I/O error", name)

    monkeypatch.setattr(keys._Lock, "make_placeholder", make_placeholder)
    with pytest.raises(OSError) as raised:
        keys._acquire_owned_dir(lock_dir)
    assert raised.value.errno == errno.EIO
    assert not lock_dir.exists()
    monkeypatch.undo()
    token = keys._acquire_owned_dir(lock_dir)  # nothing blocks the next caller
    assert token is not None
    keys._release_owned_dir(lock_dir, token)


# 9. P2: staging recovery scans the physical directory it locked.


@_POSIX
@_FDS
def test_staging_recovery_scans_the_directory_it_locked(tmp_path: Path, monkeypatch):
    source = tmp_path / "source"
    load_or_create_private_key(source)
    pem = keys.key_dir(source) / "ed25519.pem"
    staging_name = f"ed25519.pem.{_dead_pid()}.{threading.get_ident()}.tmp"
    os.link(pem, pem.with_name(staging_name))
    home = tmp_path / "home"
    keys.key_dir(home).mkdir(parents=True)
    link = keys.key_dir(home) / "ed25519.pem"
    link.symlink_to(pem)
    moved = source / "moved"
    real_lock = keys._first_use_lock

    @contextlib.contextmanager
    def first_use_lock(*a, **k):
        with real_lock(*a, **k):
            if not moved.exists():
                keys.key_dir(source).rename(moved)
                keys.key_dir(source).mkdir()
            yield

    monkeypatch.setattr(_key_files, "_first_use_lock", first_use_lock)
    keys._clear_dead_staging_beside(link, keys.key_dir(home))
    assert moved.exists()
    assert not (moved / staging_name).exists()
    assert os.stat(moved / "ed25519.pem").st_nlink == 1
