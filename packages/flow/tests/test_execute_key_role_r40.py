"""Codex R40: Execute and Reward check a key's role through its pinned
directory; a symlinked key is bound in the directory it was read from; first
use of the machine and demo slots is serialized; a demo directory reached by
alias checks its physical machine slot; ``..`` after an ordinary directory
keeps the aliases before it, needs search permission, and Windows paths keep
their anchor; keys sharing a provisioning directory never share a role
record; a refused key writes no record; a PEM open to others is refused
before any byte of it is read."""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
from pathlib import Path, PureWindowsPath

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from cryptography.hazmat.primitives import serialization  # noqa: E402

from openadapt_flow.execute import _key_roles, keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    DEMO_KEY_DIR,
    fingerprint_of,
    load_or_create_private_key,
    remember_issuer,
)
from openadapt_flow.seal_keys import KeyUnavailable, resolve_signer  # noqa: E402

from .test_execute_key_role_r35 import _role  # noqa: E402
from .test_execute_key_role_r38 import _hex, _pem, _refused, _write_pem  # noqa: E402
from .test_execute_key_role_r41 import _record_name  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_PERMS = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions"
)


def _count_pinned_checks(monkeypatch) -> list[bool]:
    calls: list[bool] = []
    real = keys.PinnedKeyDir.check_role

    def counted(self, key, *, demo):
        calls.append(demo)
        return real(self, key, demo=demo)

    monkeypatch.setattr(keys.PinnedKeyDir, "check_role", counted)
    return calls


# 1. P1: Execute and Reward check their keys through the pinned directory.


def test_an_execute_restart_checks_both_keys_through_their_pinned_directory(
    tmp_path: Path, monkeypatch
):
    from openadapt_flow.execute.service import ExecuteService

    ExecuteService(tmp_path / "worker")
    calls = _count_pinned_checks(monkeypatch)
    ExecuteService(tmp_path / "worker")
    assert False in calls and True in calls


def test_a_reward_restart_checks_its_key_through_its_pinned_directory(
    tmp_path: Path, monkeypatch
):
    from openadapt_flow.mockmed.reward_seed import seed_mockmed
    from openadapt_flow.reward.worker import RewardWorker

    data = tmp_path / "reward"
    key = load_or_create_private_key(data)
    contract = seed_mockmed(
        data, key, "self_signed:" + fingerprint_of(key.public_key())
    )["tier2"]
    RewardWorker(contract, data)
    calls = _count_pinned_checks(monkeypatch)
    RewardWorker(contract, data)
    assert True in calls


# 2. P1: a linked key is bound in the directory it was read from.


@_POSIX
def test_a_link_swapped_after_loading_binds_the_target_that_was_read(
    tmp_path: Path, monkeypatch
):
    key = keys.Ed25519PrivateKey.generate()
    first = _write_pem(tmp_path / "first" / "ed25519.pem", key)
    second = _write_pem(tmp_path / "second" / "ed25519.pem", key)
    home = tmp_path / "home"
    keys.key_dir(home).mkdir(parents=True)
    _pem(home).symlink_to(first)
    real_load = serialization.load_pem_private_key
    swapped: list[bool] = []

    def load_then_swap(*args, **kwargs):
        loaded = real_load(*args, **kwargs)
        if not swapped:
            swapped.append(True)
            _pem(home).unlink()
            _pem(home).symlink_to(second)
        return loaded

    monkeypatch.setattr(serialization, "load_pem_private_key", load_then_swap)
    load_or_create_private_key(home, demo=False)
    assert (first.parent / "ed25519.role.json").exists()
    assert not (second.parent / "ed25519.role.json").exists()


# 3. P1: first use of the machine and demo slots is serialized.


def test_concurrent_first_use_of_both_slots_gives_a_copied_key_one_role(
    tmp_path: Path, monkeypatch
):
    home = tmp_path / "home"
    key = keys.Ed25519PrivateKey.generate()
    _write_pem(_pem(home), key)
    _write_pem(_pem(home / DEMO_KEY_DIR), key)
    barrier = threading.Barrier(2, timeout=2)
    real_publish = keys._publish_role_record

    def publish_together(*args, **kwargs):
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(_key_roles, "_publish_role_record", publish_together)
    outcomes: dict[bool, BaseException | None] = {}

    def bind(demo: bool) -> None:
        try:
            load_or_create_private_key(home / DEMO_KEY_DIR if demo else home, demo=demo)
            outcomes[demo] = None
        except BaseException as exc:  # recorded, then asserted below
            outcomes[demo] = exc

    threads = [threading.Thread(target=bind, args=(demo,)) for demo in (False, True)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert sorted(outcomes) == [False, True]
    failures = [exc for exc in outcomes.values() if exc is not None]
    assert len(failures) == 1
    assert isinstance(failures[0], ValueError)
    assert _role(home).exists() != _role(home / DEMO_KEY_DIR).exists()


# 4. P1: a demo directory reached by alias checks its physical machine slot.


@_POSIX
@pytest.mark.parametrize("alias", ["plain", "demo-to-demo"])
def test_a_demo_alias_checks_the_physical_machine_slot(tmp_path: Path, alias):
    worker = tmp_path / "worker"
    key = load_or_create_private_key(worker, demo=False)
    keys.key_dir(worker / DEMO_KEY_DIR).mkdir(parents=True)
    shutil.copyfile(_pem(worker), _pem(worker / DEMO_KEY_DIR))
    _pem(worker / DEMO_KEY_DIR).chmod(0o600)
    if alias == "plain":
        link = tmp_path / "data"
    else:
        (tmp_path / "home1").mkdir()
        link = tmp_path / "home1" / DEMO_KEY_DIR
    link.symlink_to(worker / DEMO_KEY_DIR)
    with pytest.raises(ValueError):
        load_or_create_private_key(link, demo=True)
    assert not _role(worker / DEMO_KEY_DIR).exists()
    assert _role(worker).exists() and key


# 5. P1: ``..`` after an ordinary directory keeps the aliases before it.


@_POSIX
def test_a_dot_dot_after_an_ordinary_directory_keeps_the_alias(tmp_path: Path):
    site, storage = tmp_path / "site", tmp_path / "storage"
    (storage / "sub").mkdir(parents=True)
    site.mkdir()
    (site / "alias").symlink_to(storage)
    assert keys._logical_path(site / "alias" / "sub" / ".." / "item") == (
        site / "alias" / "item"
    )
    (site / "link").symlink_to(storage / "sub")
    assert keys._logical_path(site / "link" / ".." / "item") == (
        storage.resolve() / "item"
    )


@_POSIX
def test_a_dot_dot_after_an_ordinary_directory_keeps_the_archive_above_the_alias(
    tmp_path: Path,
):
    site, storage = tmp_path / "site", tmp_path / "storage"
    (storage / "sub").mkdir(parents=True)
    site.mkdir()
    (site / "alias").symlink_to(storage)
    key = keys.Ed25519PrivateKey.generate()
    _write_pem(storage / "key.pem", key)
    remember_issuer(site, key, demo=True)
    _refused(f"file:{site}/alias/sub/../key.pem", tmp_path / "seal")


# 6. P2: keys sharing one provisioning directory never share a role record.


@_POSIX
def test_two_keys_in_one_vault_each_keep_their_own_binding(tmp_path: Path):
    vault = tmp_path / "vault"
    pems = {
        name: _write_pem(vault / name, keys.Ed25519PrivateKey.generate())
        for name in ("key_a.pem", "key_b.pem")
    }
    for name, pem in pems.items():
        home = tmp_path / name
        keys.key_dir(home).mkdir(parents=True)
        _pem(home).symlink_to(pem)
        load_or_create_private_key(home, demo=False)
        assert (vault / _record_name(pem)).exists()
    assert not (vault / "ed25519.role.json").exists()
    other = tmp_path / "other"
    keys.key_dir(other).mkdir(parents=True)
    _pem(other).symlink_to(pems["key_a.pem"])
    with pytest.raises(ValueError):
        load_or_create_private_key(other, demo=True)
    assert not _role(other).exists()


@_POSIX
def test_a_file_signer_reads_its_own_pem_role_record(tmp_path: Path):
    key = keys.Ed25519PrivateKey.generate()
    pem = _write_pem(tmp_path / "vault" / "key_a.pem", key)
    (pem.parent / keys.role_record_name("key_a.pem", key)).write_text(
        json.dumps({"public_key_hex": _hex(key), "demo": True}), "ascii"
    )
    _refused(f"file:{pem}", tmp_path / "seal")


# 7. P2: a refused key leaves no record anywhere.


@_POSIX
def test_a_slot_redirected_to_a_new_key_writes_no_target_record(tmp_path: Path):
    slot = tmp_path / "slot"
    load_or_create_private_key(slot, demo=False)
    replacement = _write_pem(
        tmp_path / "vault" / "ed25519.pem", keys.Ed25519PrivateKey.generate()
    )
    _pem(slot).unlink()
    _pem(slot).symlink_to(replacement)
    with pytest.raises(ValueError):
        load_or_create_private_key(slot, demo=False)
    assert not (replacement.parent / "ed25519.role.json").exists()


# 8. P2: ``..`` needs search permission on the directory it leaves.


@_PERMS
def test_a_dot_dot_out_of_a_closed_directory_is_unavailable(tmp_path: Path):
    _write_pem(tmp_path / "item", keys.Ed25519PrivateKey.generate())
    closed = tmp_path / "closed"
    closed.mkdir()
    closed.chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            keys._logical_path(closed / ".." / "item")
        with pytest.raises(KeyUnavailable) as caught:
            resolve_signer(f"file:{closed}/../item", home=tmp_path / "seal")
    finally:
        closed.chmod(0o700)
    assert caught.value.code == "key_unavailable"


# 9. P2: Windows rooted and drive-relative paths keep their anchor.


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (r"C:\vault\item", r"C:\vault\item"),
        (r"\vault\item", r"C:\vault\item"),
        (r"D:item", r"D:\elsewhere\item"),
        (r"c:item", r"C:\work\item"),
        (r"item", r"C:\work\item"),
    ],
)
def test_windows_paths_keep_their_anchor(raw: str, expected: str):
    drives = {"D:": r"D:\elsewhere"}
    logical = keys._logical_path(
        PureWindowsPath(raw),
        cwd=PureWindowsPath(r"C:\work"),
        drive_cwd=drives.__getitem__,
    )
    assert logical == PureWindowsPath(expected)


# 10. P2: a PEM open to others is refused before any byte of it is read.


@_PERMS
def test_a_world_readable_pem_is_refused_before_it_is_read(tmp_path: Path, monkeypatch):
    pem = _write_pem(tmp_path / "seal.pem", keys.Ed25519PrivateKey.generate())
    pem.write_bytes(pem.read_bytes().ljust(1024, b"\n"))
    pem.chmod(0o644)
    read: list[int] = []
    real_read = os.read

    def counted(fd: int, n: int) -> bytes:
        data = real_read(fd, n)
        read.append(len(data))
        return data

    monkeypatch.setattr(os, "read", counted)
    with pytest.raises(KeyUnavailable) as caught:
        resolve_signer(f"file:{pem}", home=tmp_path / "seal")
    monkeypatch.undo()
    assert caught.value.code == "key_file_permissions"
    assert sum(read) == 0
