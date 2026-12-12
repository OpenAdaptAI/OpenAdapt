"""Codex R42: a non-default key file's role record is named by its public
key, so every spelling of one file binds one record, and records named for
the key file by earlier versions are still read; role locks are taken once
per directory, however it is spelled, and in the key file's own directory;
an ``ed25519.pem`` linked into a ``demo/keys`` checks its machine slot; the
slot's record is written where the key was read; and a record already
published is removed when a later step fails."""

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

from openadapt_flow.execute import _key_roles, keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    DEMO_KEY_DIR,
    load_or_create_private_key,
)

from .test_execute_key_role_r35 import _role  # noqa: E402
from .test_execute_key_role_r38 import _hex, _pem, _write_pem  # noqa: E402
from .test_execute_key_role_r41 import _linked_home  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")


def _case_insensitive(directory: Path) -> bool:
    probe = directory / "CaseProbe"
    probe.touch()
    try:
        return (directory / "caseprobe").exists()
    finally:
        probe.unlink()


def _record(key: keys.Ed25519PrivateKey, *, demo: bool) -> str:
    return json.dumps({"public_key_hex": _hex(key), "demo": demo})


# 1. P1: records named for the key file by earlier versions are still read.


@_POSIX
@pytest.mark.parametrize("legacy", ["named", "hashed"])
def test_a_role_record_named_for_the_key_file_is_still_read(
    tmp_path: Path, legacy: str
):
    key = keys.Ed25519PrivateKey.generate()
    pem = _write_pem(tmp_path / "vault" / "key_a.pem", key)
    if legacy == "named":
        name = "key_a.pem.role.json"
    else:
        digest = hashlib.sha256(b"key_a.pem").hexdigest()[:32]
        name = f"pem-{digest}.role.json"
    (pem.parent / name).write_text(_record(key, demo=True), "ascii")
    home = _linked_home(tmp_path / "home", pem)
    with pytest.raises(ValueError):
        load_or_create_private_key(home, demo=False)
    assert not _role(home).exists()


# 2. P1: two spellings of one key file bind one record.


@_POSIX
def test_two_case_spellings_of_one_key_file_bind_one_record(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    if not _case_insensitive(vault):
        pytest.skip("needs a case-insensitive file system")
    pem = _write_pem(vault / "KeyA.pem", keys.Ed25519PrivateKey.generate())
    load_or_create_private_key(_linked_home(tmp_path / "one", pem), demo=False)
    other = _linked_home(tmp_path / "two", vault / "keya.pem")
    with pytest.raises(ValueError):
        load_or_create_private_key(other, demo=True)
    assert not _role(other).exists()


# 3. P1: two spellings of one directory take its lock once.


@_POSIX
def test_two_case_spellings_of_one_home_take_one_lock(tmp_path: Path):
    tmp_path.joinpath("probe").mkdir()
    if not _case_insensitive(tmp_path / "probe"):
        pytest.skip("needs a case-insensitive file system")
    keys.key_dir(tmp_path / "flow").mkdir(parents=True)
    outcome: list[BaseException | None] = []

    def bind() -> None:
        try:
            load_or_create_private_key(
                tmp_path / "FLOW",
                demo=False,
                extra_key_dirs=(keys.key_dir(tmp_path / "flow"),),
            )
            outcome.append(None)
        except BaseException as exc:  # recorded, then asserted below
            outcome.append(exc)

    thread = threading.Thread(target=bind, daemon=True)
    thread.start()
    thread.join(10)
    assert outcome == [None], "binding deadlocked on its own lock"


# 4. P1: no binder relies on a vault record another may still remove.


@_POSIX
def test_a_vault_record_another_home_relied_on_is_never_rolled_back(
    tmp_path: Path, monkeypatch
):
    pem = _write_pem(tmp_path / "vault" / "x.pem", keys.Ed25519PrivateKey.generate())
    one = _linked_home(tmp_path / "one", pem)
    two = _linked_home(tmp_path / "two", pem)
    vault_written, two_done = threading.Event(), threading.Event()
    real_publish = keys._publish_role_record

    def publish(path, *args, **kwargs):
        if path == keys.key_dir(one).resolve() / "ed25519.role.json":
            vault_written.set()
            two_done.wait(1.0)
            raise OSError(errno.EIO, "slot write failed")
        return real_publish(path, *args, **kwargs)

    monkeypatch.setattr(_key_roles, "_publish_role_record", publish)
    outcomes: dict[str, BaseException | None] = {}

    def bind(name: str, home: Path) -> None:
        try:
            load_or_create_private_key(home, demo=False)
            outcomes[name] = None
        except BaseException as exc:  # recorded, then asserted below
            outcomes[name] = exc
        if name == "two":
            two_done.set()

    first = threading.Thread(target=bind, args=("one", one))
    first.start()
    assert vault_written.wait(10)
    second = threading.Thread(target=bind, args=("two", two))
    second.start()
    first.join(30)
    second.join(30)
    assert isinstance(outcomes["one"], OSError)
    assert outcomes["two"] is None
    assert list(pem.parent.glob("*.role.json"))
    assert _role(two).exists()


# 5. P1: an ``ed25519.pem`` linked into a demo slot checks its machine slot.


@_POSIX
def test_a_pem_link_into_a_demo_slot_checks_the_physical_machine_slot(
    tmp_path: Path,
):
    worker = tmp_path / "worker"
    key = load_or_create_private_key(worker, demo=False)
    _write_pem(_pem(worker / DEMO_KEY_DIR), key)
    alias = _linked_home(tmp_path / "alias", _pem(worker / DEMO_KEY_DIR))
    with pytest.raises(ValueError):
        load_or_create_private_key(alias, demo=True)
    assert not _role(worker / DEMO_KEY_DIR).exists()
    assert not _role(alias).exists()


# 6. P2: the slot's record is written where the key was read.


@_POSIX
@pytest.mark.skipif(not keys._LINK_AT, reason="needs directory descriptors")
def test_a_slot_renamed_during_first_use_is_bound_where_the_key_was_read(
    tmp_path: Path, monkeypatch
):
    pem = _write_pem(tmp_path / "vault" / "x.pem", keys.Ed25519PrivateKey.generate())
    home = _linked_home(tmp_path / "home", pem)
    slot, moved = keys.key_dir(home), tmp_path / "home" / "keys2"
    real_check = keys.PinnedKeyDir.check_role
    calls = []

    def check_then_rename(self, key, *, demo):
        real_check(self, key, demo=demo)
        calls.append(None)
        if len(calls) == 2:  # inside the bind, after the key was read
            slot.rename(moved)
            slot.mkdir()

    monkeypatch.setattr(keys.PinnedKeyDir, "check_role", check_then_rename)
    load_or_create_private_key(home, demo=False)
    assert (moved / "ed25519.role.json").exists()
    assert not (slot / "ed25519.role.json").exists()


# 7. P2: a record already published is removed when a later step fails.


@_POSIX
def test_a_failed_temp_cleanup_after_publication_leaves_no_record(
    tmp_path: Path, monkeypatch
):
    pem = _write_pem(tmp_path / "vault" / "x.pem", keys.Ed25519PrivateKey.generate())
    home = _linked_home(tmp_path / "home", pem)
    real_unlink = os.unlink

    def unlink(name, *args, **kwargs):
        text = Path(os.fsdecode(name)).name
        record = text.split(".role.json")[0] + ".role.json"
        if text.endswith(".tmp") and (pem.parent / record).exists():
            raise OSError(errno.EIO, "temp cleanup failed", text)
        return real_unlink(name, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    with pytest.raises((OSError, ValueError)):
        load_or_create_private_key(home, demo=False)
    monkeypatch.undo()
    assert not list(pem.parent.glob("*.role.json"))
    assert not _role(home).exists()
