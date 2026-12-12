"""Codex R48: a receipt the sealed index records is never "no receipt", and
a sealed set that can't be opened refuses as ``receipt_unreadable``; a
receipt and a Seal on one run are published under one lock, in either order;
a reward bundle's synthetic marker is opened and read, once per load; a
directory opened for listing that is then denied is never empty; a legacy
lock is cleared only through the directory inspected; a lock we just made is
ours to set up, whatever the umask, and a denial in it is raised; and a
failed close in ``PinnedKeyDir`` never leaks the other descriptors."""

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

from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey,
)

from openadapt_flow import offline_seal, sealed_set  # noqa: E402
from openadapt_flow.execute import _key_files, _key_lock, keys  # noqa: E402
from openadapt_flow.offline_seal import (  # noqa: E402
    SEAL_FILE,
    LocalSealError,
    ManifestUnreadable,
    seal_run,
    signer_for,
)
from openadapt_flow.receipt_record import (  # noqa: E402
    ReceiptRecordError,
    write_receipt_record,
)
from openadapt_flow.seal_keys import SoftwareSigner  # noqa: E402

from .test_execute_key_role_r44 import _dead_pid  # noqa: E402
from .test_execute_key_role_r47 import _bundle  # noqa: E402
from .test_handoff import REPORT  # noqa: E402
from .test_synthetic_receipts import _encrypted_env  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_NOT_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything"
)


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "seal-home"
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(home))
    for name in ("OPENADAPT_SEAL_KEY", "OPENADAPT_SEAL_KEY_FILE", "OPENADAPT_RECEIPT"):
        monkeypatch.delenv(name, raising=False)
    return home


def _plain_run(tmp_path: Path, name: str = "run") -> Path:
    run = tmp_path / name
    run.mkdir()
    (run / "report.json").write_text(json.dumps(REPORT, indent=2))
    return run


def _sealed_run_with_receipt(tmp_path: Path) -> Path:
    """A finished encrypted run whose authenticated index records a
    plaintext ``receipt.json`` (adopted as a structural file)."""
    from openadapt_flow import crypto

    run = tmp_path / "sealed"
    writer = sealed_set.SealedSetWriter(run, "run", crypto.resolve_key(None))
    writer.write("report.json", json.dumps(REPORT).encode())
    (run / "receipt.json").write_text("{}", "utf-8")
    writer.finalize(adopt_external=True)
    assert sealed_set.open_set(run).codec("receipt.json") == "plain"
    return run


# 1. P1: a receipt the authenticated index records, gone, is not "none".


def test_a_recorded_receipt_that_is_gone_refuses(home, tmp_path, monkeypatch):
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _sealed_run_with_receipt(tmp_path)
        (run / "receipt.json").unlink()  # a partial restore
        opened = sealed_set.open_set(run)
        assert opened.recorded("receipt.json")
        assert not opened.is_file("receipt.json")
        with pytest.raises(ManifestUnreadable):
            offline_seal._check_receipt_provenance(run, b"{}", object(), None, None)
        with pytest.raises(LocalSealError) as refused:
            seal_run(run, home=home)
        assert refused.value.code == "receipt_unreadable"
        assert not (run / SEAL_FILE).exists()
    finally:
        at_rest._reset_for_tests()


# 7. P2: a sealed set that can't be opened for the receipt check maps cleanly.


def test_a_set_that_cant_be_opened_for_the_receipt_is_receipt_unreadable(
    home, tmp_path, monkeypatch
):
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _sealed_run_with_receipt(tmp_path)
        real_open = sealed_set.open_set

        def open_set(root, key=None):
            frame = sys._getframe(1)
            while frame is not None:
                if frame.f_code.co_name == "_check_receipt_provenance":
                    raise sealed_set.SealedSetError("injected reader failure")
                frame = frame.f_back
            return real_open(root, key)

        monkeypatch.setattr(sealed_set, "open_set", open_set)
        with pytest.raises(ManifestUnreadable):
            offline_seal._check_receipt_provenance(run, b"{}", object(), None, None)
        with pytest.raises(LocalSealError) as refused:
            seal_run(run, home=home)
        assert refused.value.code == "receipt_unreadable"
    finally:
        at_rest._reset_for_tests()


# 2. P1: a receipt and a Seal on one run share one lock, in either order.


def _race(first, second, pause_target, pause_name, monkeypatch):
    """Run ``first`` until it reaches ``pause_target.pause_name`` (inside its
    lock, on a fix), start ``second``, let it run, then let ``first`` go.
    Returns each one's outcome: the value, or the exception raised."""
    reached, release = threading.Event(), threading.Event()
    real = getattr(pause_target, pause_name)

    def paused(*args, **kwargs):
        result = real(*args, **kwargs)
        if threading.current_thread().name == "first":
            reached.set()
            assert release.wait(20)
        return result

    monkeypatch.setattr(pause_target, pause_name, paused)
    outcomes: dict[str, object] = {}

    def run(name, call):
        try:
            outcomes[name] = call()
        except Exception as exc:  # recorded for the assertions below
            outcomes[name] = exc

    one = threading.Thread(target=run, args=("first", first), name="first")
    one.start()
    assert reached.wait(20)
    two = threading.Thread(target=run, args=("second", second), name="second")
    two.start()
    two.join(1.0)  # without a shared lock, the second finishes meanwhile
    release.set()
    one.join(30)
    two.join(30)
    return outcomes["first"], outcomes["second"]


def test_a_receipt_writer_first_makes_a_concurrent_seal_refuse(
    home, tmp_path, monkeypatch
):
    from openadapt_flow import _receipt_statement

    run = _plain_run(tmp_path)
    other = SoftwareSigner(Ed25519PrivateKey.generate(), "generated")
    receipt, seal = _race(
        lambda: write_receipt_record(run, signer=other, home=home),
        lambda: seal_run(run, home=home),
        _receipt_statement,
        "build_statement",
        monkeypatch,
    )
    assert isinstance(receipt, dict)
    assert isinstance(seal, LocalSealError), seal
    assert seal.code == "receipt_signed_elsewhere"
    assert not (run / SEAL_FILE).exists()


def test_a_seal_first_makes_a_concurrent_receipt_writer_refuse(
    home, tmp_path, monkeypatch
):
    run = _plain_run(tmp_path)
    other = SoftwareSigner(Ed25519PrivateKey.generate(), "generated")
    seal, receipt = _race(
        lambda: seal_run(run, home=home),
        lambda: write_receipt_record(run, signer=other, home=home),
        offline_seal,
        "_check_receipt_provenance",
        monkeypatch,
    )
    assert isinstance(seal, offline_seal.LocalSealV1), seal
    assert isinstance(receipt, ReceiptRecordError), receipt
    assert receipt.code == "sealed_elsewhere"
    assert not (run / "receipt.json").exists()


@pytest.mark.parametrize("seal_first", [False, True])
def test_one_keys_receipt_and_seal_stand_together_in_either_order(
    home, tmp_path, seal_first
):
    run = _plain_run(tmp_path)
    if seal_first:
        seal_run(run, home=home)
        write_receipt_record(run, home=home)
    else:
        write_receipt_record(run, home=home)
        seal_run(run, home=home)
    stored = json.loads((run / SEAL_FILE).read_text())
    assert stored["key_id"] == signer_for(home).key_id
    assert (run / "receipt.json").exists()


# 3. P1 / 8. P2: the marker is opened and read, once per load.


@pytest.mark.parametrize("second", ["absent", "invalid"])
def test_a_reward_bundle_is_classified_by_one_marker_read(
    tmp_path: Path, monkeypatch, second: str
):
    from openadapt_flow.reward import models
    from openadapt_flow.reward.models import BundleError, RewardBundle

    contract = _bundle(tmp_path, "environment_independent")
    calls: list[Path] = []

    def looked(marker: Path) -> bool:
        calls.append(marker)
        if len(calls) == 1:
            return True
        if second == "absent":
            return False
        raise BundleError("a second, different read")

    monkeypatch.setattr(models, "_synthetic_marker_present", looked)
    loaded = RewardBundle.load(contract)
    assert loaded.synthetic_app is True
    assert len(calls) == 1
    if second == "absent":  # a direct build still reads the marker itself
        built = RewardBundle(
            directory=loaded.directory,
            contract=loaded.contract,
            required_effects=loaded.required_effects,
            forbidden_effects=loaded.forbidden_effects,
            oracle=loaded.oracle,
        )
        assert len(calls) == 2 and built.synthetic_app is False


@_POSIX
@_NOT_ROOT
def test_a_marker_that_cannot_be_read_is_refused(tmp_path: Path):
    from openadapt_flow.reward.models import (
        SYNTHETIC_APP_FILE,
        BundleError,
        RewardBundle,
    )

    contract = _bundle(tmp_path, "environment_independent")
    marker = contract / SYNTHETIC_APP_FILE
    marker.write_text('{"synthetic_app": true}', "utf-8")
    marker.chmod(0)
    try:
        with pytest.raises(BundleError):
            RewardBundle.load(contract)
    finally:
        marker.chmod(0o600)
    good = RewardBundle.load(contract)
    assert good.synthetic_app is True
    marker.chmod(0)
    try:
        with pytest.raises(ValueError):  # a direct build still reads it
            RewardBundle(
                directory=good.directory,
                contract=good.contract,
                required_effects=good.required_effects,
                forbidden_effects=good.forbidden_effects,
                oracle=good.oracle,
            )
    finally:
        marker.chmod(0o600)


# 4. P1: a descriptor opened for listing that is denied is never empty.


@_POSIX
@pytest.mark.skipif(not keys._DIR_FDS, reason="needs directory descriptors")
def test_a_denied_listing_on_a_listing_descriptor_raises(tmp_path, monkeypatch):
    real = os.listdir

    def listdir(path=".", *a, **k):
        if isinstance(path, int):
            raise PermissionError(errno.EACCES, "denied")
        return real(path, *a, **k)

    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        monkeypatch.setattr(keys.os, "listdir", listdir)
        with pytest.raises(ValueError):
            keys._list_records(tmp_path, fd, search_only=False)
        assert keys._list_records(tmp_path, fd, search_only=True) == []
    finally:
        monkeypatch.undo()
        os.close(fd)
    assert keys._list_records(tmp_path / "missing", None) == []


# 5. P1: a legacy lock is cleared only through the directory inspected.


@_POSIX
@pytest.mark.parametrize("by_fd", [False, True])
def test_a_fresh_legacy_holder_keeps_its_pid(tmp_path, monkeypatch, by_fd):
    lock_dir = tmp_path / ".key-role.lock"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text(str(_dead_pid()), "ascii")
    fresh = str(os.getpid())
    swapped: list[bool] = []

    def pid_alive(pid: int) -> bool:
        if not swapped:
            # Another waiter clears the stale lock meanwhile, and a fresh
            # legacy holder takes a new one at the same name.
            (lock_dir / "pid").unlink()
            lock_dir.rmdir()
            lock_dir.mkdir()
            (lock_dir / "pid").write_text(fresh, "ascii")
            swapped.append(True)
        return False

    monkeypatch.setattr(_key_lock, "_pid_alive", pid_alive)
    parent_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY) if by_fd else None
    try:
        keys._break_stale_lock(lock_dir, dir_fd=parent_fd)
    finally:
        if parent_fd is not None:
            os.close(parent_fd)
    assert swapped
    assert (lock_dir / "pid").read_text("ascii") == fresh


# 6. P2: a lock we just made is ours to set up; a denial in it is raised.


@_POSIX
@_NOT_ROOT
def test_a_restrictive_umask_never_strands_a_lock(tmp_path: Path):
    lock_dir = tmp_path / ".key-role.lock"
    previous = os.umask(0o777)
    token = None
    try:
        token = keys._acquire_owned_dir(lock_dir)
    finally:
        os.umask(previous)
        if token is None and lock_dir.exists():
            lock_dir.chmod(0o700)  # so pytest can remove what a failure left
    assert token is not None
    keys._release_owned_dir(lock_dir, token)
    assert not lock_dir.exists()


@_POSIX
def test_a_denied_placeholder_in_our_own_lock_raises(tmp_path: Path, monkeypatch):
    lock_dir = tmp_path / ".key-role.lock"

    def denied(self, name: str) -> None:
        raise PermissionError(errno.EACCES, "denied", name)

    monkeypatch.setattr(keys._Lock, "make_placeholder", denied)
    with pytest.raises(PermissionError):
        keys._acquire_owned_dir(lock_dir)
    assert not lock_dir.exists()


# 9. P2: one failed close never leaks the other descriptors.


def _closing_with_first_failure(attempted: list[int]):
    real = os.close

    def close(fd: int) -> None:
        attempted.append(fd)
        real(fd)
        if len(attempted) == 1:
            raise OSError(errno.EIO, "I/O error")

    return real, close


def _assert_closed(fds: list[int]) -> None:
    for fd in fds:
        with pytest.raises(OSError) as raised:
            os.fstat(fd)
        assert raised.value.errno == errno.EBADF


@_POSIX
@pytest.mark.skipif(not keys._DIR_FDS, reason="needs directory descriptors")
def test_a_failed_close_on_exit_closes_the_rest(tmp_path: Path):
    slot = tmp_path / "a" / "b"
    slot.mkdir(parents=True)
    pinned = keys.PinnedKeyDir(slot)
    pinned.__enter__()
    held = list(pinned.fds or ())
    assert len(held) == 3
    attempted: list[int] = []
    real, close = _closing_with_first_failure(attempted)
    keys.os.close = close
    try:
        with pytest.raises(OSError):
            pinned.__exit__(None, None, None)
    finally:
        keys.os.close = real
    assert sorted(attempted) == sorted(held)
    _assert_closed(held)
    assert pinned.fds is None


@_POSIX
@pytest.mark.skipif(not keys._DIR_FDS, reason="needs directory descriptors")
def test_a_failed_close_after_a_failed_enter_closes_the_rest(
    tmp_path: Path, monkeypatch
):
    slot = tmp_path / "a" / "b"
    slot.mkdir(parents=True)
    attempted: list[int] = []

    def search_only(fd: int) -> bool:
        raise OSError(errno.EIO, "flag lookup failed")

    monkeypatch.setattr(_key_files, "_search_only", search_only)
    real, close = _closing_with_first_failure(attempted)
    keys.os.close = close
    try:
        with pytest.raises(OSError) as raised:
            keys.PinnedKeyDir(slot).__enter__()
    finally:
        keys.os.close = real
    assert str(raised.value).endswith("flag lookup failed")
    assert len(attempted) == 3
    _assert_closed(attempted)
