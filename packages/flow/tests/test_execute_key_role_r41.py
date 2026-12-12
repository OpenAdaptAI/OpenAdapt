"""Codex R41: a target role record is published through the directory held
open since the key was read, and every record a bind created is removed when
a later one cannot be written; a home named ``demo`` shares one lock with its
demo slot; a ``keys`` symlinked into a ``demo`` data dir checks its physical
machine slot; a file signer reads its named PEM's own role record beside the
symlink; a Reward worker with an external key directory checks its own
slots and archive first; a same-directory PEM alias is bound under its own
name; and role record names are bounded and never collide."""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from openadapt_flow.execute import _key_roles, keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    DEMO_KEY_DIR,
    fingerprint_of,
    load_or_create_private_key,
    remember_issuer,
)

from .test_execute_key_role_r34 import _ordinary_contract  # noqa: E402
from .test_execute_key_role_r35 import _role  # noqa: E402
from .test_execute_key_role_r38 import _hex, _pem, _refused, _write_pem  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_PERMS = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions"
)


def _record_name(pem: Path) -> str:
    key = serialization.load_pem_private_key(pem.read_bytes(), password=None)
    assert isinstance(key, keys.Ed25519PrivateKey)
    return keys.role_record_name(pem.name, key)


def _linked_home(home: Path, target: Path) -> Path:
    keys.key_dir(home).mkdir(parents=True, exist_ok=True)
    _pem(home).symlink_to(target)
    return home


# 1. P1: the target record is written through the directory held open.


@_POSIX
@pytest.mark.skipif(not keys._DIR_FDS, reason="needs directory descriptors")
def test_a_vault_renamed_during_first_use_is_bound_where_the_key_was_read(
    tmp_path: Path, monkeypatch
):
    vault = tmp_path / "vault"
    pem = _write_pem(vault / "x.pem", keys.Ed25519PrivateKey.generate())
    home = _linked_home(tmp_path / "home", pem)
    moved = tmp_path / "vault2"
    real_check = keys.PinnedKeyDir.check_role

    def check_then_rename(self, key, *, demo):
        real_check(self, key, demo=demo)
        if not moved.exists():
            vault.rename(moved)
            vault.mkdir()

    monkeypatch.setattr(keys.PinnedKeyDir, "check_role", check_then_rename)
    record = _record_name(pem)
    load_or_create_private_key(home, demo=False)
    assert (moved / record).exists()
    assert not (vault / record).exists()


# 2. P1: a home named ``demo`` and its demo slot share one lock.


def test_a_home_named_demo_and_its_demo_slot_bind_a_copied_key_once(
    tmp_path: Path, monkeypatch
):
    home = tmp_path / "site" / DEMO_KEY_DIR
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


# 3. P1: a ``keys`` symlinked into a demo data dir checks the machine slot.


@_POSIX
def test_a_keys_link_into_a_demo_dir_checks_the_physical_machine_slot(
    tmp_path: Path,
):
    worker = tmp_path / "worker"
    key = load_or_create_private_key(worker, demo=False)
    _write_pem(_pem(worker / DEMO_KEY_DIR), key)
    alias = tmp_path / "alias"
    alias.mkdir()
    keys.key_dir(alias).symlink_to(keys.key_dir(worker / DEMO_KEY_DIR))
    with pytest.raises(ValueError):
        load_or_create_private_key(alias, demo=True)
    assert not _role(worker / DEMO_KEY_DIR).exists()
    assert _role(worker).exists()


# 4. P1: a file signer reads its named PEM's role record beside the link.


@_POSIX
def test_a_file_signer_reads_the_logical_pem_role_record(tmp_path: Path):
    key = keys.Ed25519PrivateKey.generate()
    blob = _write_pem(tmp_path / "vault" / "blob.pem", key)
    site = tmp_path / "site"
    site.mkdir()
    (site / keys.role_record_name("a.pem", key)).write_text(
        json.dumps({"public_key_hex": _hex(key), "demo": True}), "ascii"
    )
    (site / "a.pem").symlink_to(blob)
    _refused(f"file:{site}/a.pem", tmp_path / "seal")


# 5. P1: a Reward worker with an external key dir checks its own slots first.


def _reward_contract(tmp_path: Path) -> Path:
    from openadapt_flow.mockmed.reward_seed import seed_mockmed

    seed, seed_key = tmp_path / "seed", keys.Ed25519PrivateKey.generate()
    seed_mockmed(seed, seed_key, "self_signed:" + fingerprint_of(seed_key.public_key()))
    return _ordinary_contract(tmp_path / "contract", seed, seed_key)


@pytest.mark.parametrize("where", ["demo-slot", "archive"])
def test_a_reward_worker_with_an_external_key_checks_its_own_slots_first(
    tmp_path: Path, where: str
):
    from openadapt_flow.reward.worker import RewardWorker

    contract = _reward_contract(tmp_path)
    data, external = tmp_path / "reward", tmp_path / "external"
    key = keys.Ed25519PrivateKey.generate()
    _write_pem(_pem(external), key)
    if where == "demo-slot":
        keys.key_dir(data / DEMO_KEY_DIR).mkdir(parents=True)
        _role(data / DEMO_KEY_DIR).write_text(
            json.dumps({"public_key_hex": _hex(key), "demo": True}), "ascii"
        )
    else:
        remember_issuer(data, key, demo=True)
    with pytest.raises(ValueError):
        RewardWorker(contract, data, key_dir=external)
    assert not _role(external).exists()


# 6. P2: a bind that cannot write every record leaves none of them.


@_PERMS
def test_a_read_only_slot_leaves_no_record_in_the_vault(tmp_path: Path):
    pem = _write_pem(tmp_path / "vault" / "x.pem", keys.Ed25519PrivateKey.generate())
    service = _linked_home(tmp_path / "service", pem)
    keys.key_dir(service).chmod(0o555)
    try:
        with pytest.raises((OSError, ValueError)):
            load_or_create_private_key(service, demo=False)
    finally:
        keys.key_dir(service).chmod(0o755)
    assert not (pem.parent / _record_name(pem)).exists()
    assert not _role(service).exists()


# 7. P2: a same-directory PEM alias is bound under its own name too.


@_POSIX
def test_a_same_directory_pem_alias_binds_its_target_record(tmp_path: Path):
    home = tmp_path / "home"
    key = keys.Ed25519PrivateKey.generate()
    _write_pem(keys.key_dir(home) / "alternate.pem", key)
    _pem(home).symlink_to("alternate.pem")
    load_or_create_private_key(home, demo=False)
    assert (
        keys.key_dir(home) / _record_name(keys.key_dir(home) / "alternate.pem")
    ).exists()
    assert _role(home).exists()
    other = _linked_home(tmp_path / "other", keys.key_dir(home) / "alternate.pem")
    with pytest.raises(ValueError):
        load_or_create_private_key(other, demo=True)


# 8. P2: role record names are bounded and never collide.


@_POSIX
def test_keys_named_ed25519_and_ed25519_pem_keep_separate_records(tmp_path: Path):
    vault = tmp_path / "vault"
    bare = _write_pem(vault / "ed25519", keys.Ed25519PrivateKey.generate())
    named = _write_pem(vault / "ed25519.pem", keys.Ed25519PrivateKey.generate())
    load_or_create_private_key(_linked_home(tmp_path / "one", bare), demo=False)
    load_or_create_private_key(_linked_home(tmp_path / "two", named), demo=True)
    assert _record_name(bare) != _record_name(named)
    assert _record_name(named) == "ed25519.role.json"


@_POSIX
def test_a_long_pem_name_binds_without_exceeding_the_name_limit(tmp_path: Path):
    name = "k" * 242 + ".pem"
    assert len(name.encode()) == 246
    pem = _write_pem(tmp_path / "vault" / name, keys.Ed25519PrivateKey.generate())
    load_or_create_private_key(_linked_home(tmp_path / "home", pem), demo=False)
    record = _record_name(pem)
    assert len(record.encode()) <= 64
    assert (pem.parent / record).exists()
