"""Codex R47: a supplied slot descriptor gets the full role check; a
receipt that cannot be looked at is never "no receipt"; a configured
signer's directory is bound wherever its lock can be made, never judged by
``os.access``; a directory whose identity cannot be read stops the bind; a
legacy lock with any owner file that cannot be read is held; a failed lock
setup removes its own owner file and the lock; staging recovery never falls
back to paths; a failed flag lookup closes every held descriptor; and a
reward bundle's synthetic marker is always checked, refused as a
``BundleError``."""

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
from openadapt_flow.execute import keys  # noqa: E402
from openadapt_flow.execute.keys import load_or_create_private_key  # noqa: E402

from .test_execute_key_role_r38 import _write_pem  # noqa: E402
from .test_execute_key_role_r44 import _dead_pid, _record  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_FDS = pytest.mark.skipif(not keys._LINK_AT, reason="needs directory descriptors")


def _eio(path: object = "") -> OSError:
    return OSError(errno.EIO, "I/O error", os.fspath(path) if path else None)


# 1. P1: a supplied slot descriptor gets the full role check.


@_POSIX
@_FDS
def test_a_supplied_slot_fd_gets_every_role_record_checked(tmp_path: Path):
    home = tmp_path / "home"
    key = load_or_create_private_key(home)  # a key, no role yet
    slot, moved = keys.key_dir(home), home / "moved"
    slot_fd = os.open(slot, os.O_RDONLY | os.O_DIRECTORY)
    try:
        slot.rename(moved)
        slot.mkdir()
        # A fingerprint-named record in the slot held open records the other
        # role; only the slot's own ``ed25519.role.json`` is absent.
        (moved / keys._key_record_name(key)).write_text(
            _record(key, demo=True), "ascii"
        )
        with keys.PinnedKeyDir(slot) as pinned:
            with pytest.raises(ValueError):
                keys.bind_key_role(
                    home, key, demo=False, pinned=pinned, slot_fd=slot_fd
                )
    finally:
        os.close(slot_fd)
    assert not (moved / keys._ROLE_NAME).exists()
    assert not (slot / keys._ROLE_NAME).exists()


# 2. P1: a receipt that cannot be looked at is never "no receipt".


@_POSIX
@pytest.mark.parametrize("code", [errno.EIO, errno.EACCES])
def test_an_unreadable_receipt_is_never_absent(tmp_path: Path, monkeypatch, code):
    run = tmp_path / "run"
    run.mkdir()
    (run / "receipt.json").write_text("{}", "utf-8")
    real_stat, real_lstat = os.stat, os.lstat

    def failing(real):
        def look(path, *a, **k):
            if os.fspath(path).endswith("receipt.json"):
                raise OSError(code, os.strerror(code), os.fspath(path))
            return real(path, *a, **k)

        return look

    monkeypatch.setattr(offline_seal.os, "stat", failing(real_stat))
    monkeypatch.setattr(offline_seal.os, "lstat", failing(real_lstat))
    signer = object()
    with pytest.raises(offline_seal.ManifestUnreadable):
        offline_seal._check_receipt_provenance(run, b"{}", signer, None, None)


@_POSIX
def test_a_missing_receipt_is_still_no_receipt(tmp_path: Path):
    run = tmp_path / "run"
    run.mkdir()
    signer = object()
    got = offline_seal._check_receipt_provenance(run, b"{}", signer, None, None)
    assert got is signer


# 3. P1: a configured signer's directory is bound without an access probe.


@_POSIX
@_FDS
def test_a_failed_access_probe_never_skips_the_signer_dir(tmp_path: Path, monkeypatch):
    key = keys.Ed25519PrivateKey.generate()
    external = _write_pem(tmp_path / "external" / "seal.pem", key).parent
    home = tmp_path / "home"
    monkeypatch.setattr(keys.os, "access", lambda *a, **k: False)
    with keys.PinnedKeyDir(external) as pinned:
        pinned.key_name = "seal.pem"
        keys.bind_machine_role(key.public_key(), home=home, pinned=pinned)
    record = keys._key_record_name(key)
    assert json.loads((external / record).read_text())["demo"] is False
    assert json.loads((keys.key_dir(home) / record).read_text())["demo"] is False


@_POSIX
@_FDS
def test_a_storage_error_locking_the_signer_dir_stops_the_bind(
    tmp_path: Path, monkeypatch
):
    key = keys.Ed25519PrivateKey.generate()
    external = _write_pem(tmp_path / "external" / "seal.pem", key).parent
    home = tmp_path / "home"
    real_mkdir = os.mkdir
    external_id = os.stat(external)

    def mkdir(path, *a, dir_fd=None, **k):
        if os.fspath(path).endswith(keys._ROLE_LOCK_NAME) and dir_fd is not None:
            st = os.fstat(dir_fd)
            if (st.st_dev, st.st_ino) == (external_id.st_dev, external_id.st_ino):
                raise _eio(path)
        return real_mkdir(path, *a, dir_fd=dir_fd, **k)

    monkeypatch.setattr(keys.os, "mkdir", mkdir)
    with keys.PinnedKeyDir(external) as pinned:
        pinned.key_name = "seal.pem"
        with pytest.raises(OSError) as raised:
            keys.bind_machine_role(key.public_key(), home=home, pinned=pinned)
    assert raised.value.errno == errno.EIO
    assert not (keys.key_dir(home) / keys._key_record_name(key)).exists()


# 4. P1: a directory whose identity cannot be read stops the bind.


@_POSIX
@_FDS
def test_an_unreadable_dir_identity_raises(tmp_path: Path, monkeypatch):
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:

        def fstat(one):
            raise _eio()

        monkeypatch.setattr(keys.os, "fstat", fstat)
        with pytest.raises(OSError) as raised:
            keys._dir_identity(tmp_path, fd)
        assert raised.value.errno == errno.EIO
    finally:
        monkeypatch.undo()
        os.close(fd)
    assert keys._dir_identity(tmp_path / "absent")[0] == "path"


@_POSIX
@_FDS
def test_a_transient_fstat_error_never_locks_one_dir_twice(tmp_path: Path, monkeypatch):
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    entered: list[int | None] = []
    real_fstat = os.fstat
    failed: list[int] = []

    def fstat(one):
        if one == fd and not failed:
            failed.append(one)
            raise _eio()
        return real_fstat(one)

    @contextlib.contextmanager
    def held_role_lock(home, dir_fd):
        entered.append(dir_fd)
        yield

    monkeypatch.setattr(keys, "_held_role_lock", held_role_lock)
    try:
        monkeypatch.setattr(keys.os, "fstat", fstat)
        with pytest.raises(OSError) as raised:
            with keys._role_locks([(tmp_path, fd), (tmp_path, fd)]):
                pass
    finally:
        monkeypatch.undo()
        os.close(fd)
    assert raised.value.errno == errno.EIO
    assert entered == []


# 5. P1: a legacy lock is judged by both of its owner files.


@_POSIX
@pytest.mark.parametrize("code", [errno.EACCES, errno.EIO])
def test_a_garbled_pid_with_an_unreadable_pid_tmp_is_held(
    tmp_path: Path, monkeypatch, code: int
):
    lock_dir = tmp_path / "x.lock"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text("garbled", "ascii")
    (lock_dir / "pid.tmp").write_text(str(os.getpid()), "ascii")
    old = time.time() - 10 * keys._STALE_PUBLISH_LOCK_S
    os.utime(lock_dir, (old, old))
    real_read = keys._read_regular_bytes

    def read(path, *, dir_fd=None):
        if os.fspath(path) == "pid.tmp" or str(path).endswith("/pid.tmp"):
            raise OSError(code, os.strerror(code), str(path))
        return real_read(path, dir_fd=dir_fd)

    monkeypatch.setattr(keys, "_read_regular_bytes", read)
    assert keys._break_stale_lock(lock_dir) is True  # held, as far as known
    assert (lock_dir / "pid").exists()
    assert (lock_dir / "pid.tmp").exists()


@_POSIX
def test_a_dead_pid_with_a_live_pid_tmp_is_held(tmp_path: Path):
    lock_dir = tmp_path / "x.lock"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text(str(_dead_pid()), "ascii")
    (lock_dir / "pid.tmp").write_text(str(os.getpid()), "ascii")
    assert keys._break_stale_lock(lock_dir) is False
    assert (lock_dir / "pid").exists()
    assert (lock_dir / "pid.tmp").exists()


@_POSIX
def test_a_garbled_aged_legacy_lock_is_still_cleared(tmp_path: Path):
    lock_dir = tmp_path / "x.lock"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text("garbled", "ascii")
    (lock_dir / "pid.tmp").write_text("garbled too", "ascii")
    old = time.time() - 10 * keys._STALE_PUBLISH_LOCK_S
    os.utime(lock_dir, (old, old))
    assert keys._break_stale_lock(lock_dir) is False
    assert not lock_dir.exists()


# 6. P2: a failed lock setup removes its own owner file and the lock.


@_POSIX
def test_an_owner_file_whose_close_fails_is_removed(tmp_path: Path, monkeypatch):
    lock_dir = tmp_path / "x.lock"
    real_touch = keys._Lock.touch

    def touch(self, name: str) -> None:
        real_touch(self, name)  # created, then the close fails
        if name.startswith(keys._OWNER_PREFIX):
            raise _eio(name)

    monkeypatch.setattr(keys._Lock, "touch", touch)
    with pytest.raises(OSError) as raised:
        keys._acquire_owned_dir(lock_dir)
    assert raised.value.errno == errno.EIO
    assert not lock_dir.exists()


@_POSIX
def test_a_denied_owner_file_in_our_own_lock_raises(tmp_path: Path, monkeypatch):
    lock_dir = tmp_path / "x.lock"

    def touch(self, name: str) -> None:
        raise PermissionError(errno.EACCES, "denied", name)

    monkeypatch.setattr(keys._Lock, "touch", touch)
    with pytest.raises(PermissionError):
        keys._acquire_owned_dir(lock_dir)
    assert not lock_dir.exists()
    monkeypatch.undo()
    token = keys._acquire_owned_dir(lock_dir)  # nothing blocks the next caller
    assert token is not None
    keys._release_owned_dir(lock_dir, token)


@_POSIX
def test_a_denied_owner_file_in_another_holders_lock_contends(
    tmp_path: Path, monkeypatch
):
    lock_dir = tmp_path / "x.lock"
    other = f"{keys._OWNER_PREFIX}{os.getpid()}.feedface"
    real_touch = keys._Lock.touch

    def touch(self, name: str) -> None:
        if name.startswith(keys._OWNER_PREFIX) and name != other:
            # Evicted meanwhile; the next holder's lock is here now.
            real_touch(self, other)
            raise PermissionError(errno.EACCES, "denied", name)
        real_touch(self, name)

    monkeypatch.setattr(keys._Lock, "touch", touch)
    assert keys._acquire_owned_dir(lock_dir) is None
    assert (lock_dir / other).exists()


# 7. P2: staging recovery stops when its directory cannot be held.


@_POSIX
@_FDS
def test_staging_recovery_stops_when_its_dir_cannot_be_held(
    tmp_path: Path, monkeypatch
):
    source = tmp_path / "source"
    load_or_create_private_key(source)
    pem = keys.key_dir(source) / "ed25519.pem"
    staging = pem.with_name(f"ed25519.pem.{_dead_pid()}.{threading.get_ident()}.tmp")
    os.link(pem, staging)
    home = tmp_path / "home"
    keys.key_dir(home).mkdir(parents=True)
    link = keys.key_dir(home) / "ed25519.pem"
    link.symlink_to(pem)
    physical = pem.parent.resolve()
    real_open_dir = keys._open_dir
    locked: list[int | None] = []
    real_lock = keys._first_use_lock

    def open_dir(name, *, dir_fd=None):
        if dir_fd is None and Path(name) == physical:
            raise _eio(name)
        return real_open_dir(name, dir_fd=dir_fd)

    @contextlib.contextmanager
    def first_use_lock(directory, *, dir_fd=None):
        locked.append(dir_fd)
        with real_lock(directory, dir_fd=dir_fd):
            yield

    monkeypatch.setattr(keys, "_open_dir", open_dir)
    monkeypatch.setattr(keys, "_first_use_lock", first_use_lock)
    keys._clear_dead_staging_beside(link, keys.key_dir(home))
    assert None not in locked
    assert staging.exists()  # left for a recovery that can hold the dir


# 8. P2: a failed flag lookup closes every held descriptor.


@_POSIX
@_FDS
def test_a_failed_flag_lookup_closes_every_held_fd(tmp_path: Path, monkeypatch):
    directory = tmp_path / "a" / "b"
    directory.mkdir(parents=True)
    opened: list[int] = []
    real_open_dir = keys._open_dir

    def open_dir(name, *, dir_fd=None):
        fd = real_open_dir(name, dir_fd=dir_fd)
        opened.append(fd)
        return fd

    def search_only(fd):
        raise _eio()

    monkeypatch.setattr(keys, "_open_dir", open_dir)
    monkeypatch.setattr(keys, "_search_only", search_only)
    pinned = keys.PinnedKeyDir(directory)
    with pytest.raises(OSError):
        pinned.__enter__()
    assert len(opened) == 3
    assert pinned.fds is None
    for fd in opened:
        with pytest.raises(OSError) as raised:
            os.fstat(fd)
        assert raised.value.errno == errno.EBADF


# 9. P2: a reward bundle's synthetic marker is always checked.


def _bundle(tmp_path: Path, environment_id: str) -> Path:
    from openadapt_flow.execute.keys import fingerprint_of
    from openadapt_flow.reward.bundle import write_bundle

    key = load_or_create_private_key(tmp_path / "reward")
    contract = tmp_path / "contract"
    write_bundle(
        contract,
        contract_id="reward_contract_r47_marker",
        oracle={"kind": "screen_dump", "path": str(tmp_path / "screen.txt")},
        channel="ocr",
        key=key,
        issuer_key_id="self_signed:" + fingerprint_of(key.public_key()),
        certify=False,
        environment_id=environment_id,
    )
    return contract


@_POSIX
@pytest.mark.parametrize("synthetic", [False, True])
@pytest.mark.parametrize("layout", ["directory", "dangling", "unreadable"])
def test_an_invalid_reward_marker_raises_bundle_error(
    tmp_path: Path, monkeypatch, synthetic: bool, layout: str
):
    from openadapt_flow.reward import models
    from openadapt_flow.reward.models import (
        SYNTHETIC_APP_FILE,
        BundleError,
        RewardBundle,
    )

    environment = (
        models.SYNTHETIC_ENVIRONMENT_ID if synthetic else "environment_independent"
    )
    contract = _bundle(tmp_path, environment)
    assert RewardBundle.load(contract).synthetic_app is synthetic
    marker = contract / SYNTHETIC_APP_FILE
    with contextlib.suppress(FileNotFoundError):
        marker.unlink()  # the environment alone still says synthetic
    if layout == "directory":
        marker.mkdir()
    elif layout == "dangling":
        marker.symlink_to(tmp_path / "nothing")
    else:
        marker.write_text('{"synthetic_app": true}', "utf-8")
        real_stat, real_lstat = os.stat, os.lstat

        def failing(real):
            def look(path, *a, **k):
                if os.fspath(path).endswith(SYNTHETIC_APP_FILE):
                    raise _eio(path)
                return real(path, *a, **k)

            return look

        monkeypatch.setattr(models.os, "stat", failing(real_stat))
        monkeypatch.setattr(models.os, "lstat", failing(real_lstat))
    with pytest.raises(BundleError):
        RewardBundle.load(contract)
