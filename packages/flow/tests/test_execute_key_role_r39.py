"""Codex R39: the demo key checks the Seal key's slot and each slot checks
the other's; a generated key reached through a symlink is bound beside its
target; a ``..`` is resolved strictly and keeps the symlinks after it; the
key's directory, parent and grandparent stay open until their records are
read; no key, role or issuer file read waits on a FIFO; a key in a
directory one may only search (mode 0100) still opens."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from cryptography.hazmat.primitives import serialization  # noqa: E402

from openadapt_flow.execute import keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    DEMO_KEY_DIR,
    bind_key_role,
    fingerprint_of,
    load_or_create_private_key,
    remember_issuer,
)
from openadapt_flow.offline_seal import demo_signer_for  # noqa: E402
from openadapt_flow.seal_keys import KeyUnavailable, resolve_signer  # noqa: E402

from .test_execute_key_role_r35 import _role  # noqa: E402
from .test_execute_key_role_r38 import _hex, _pem, _refused, _write_pem  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_PERMS = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions"
)


class _Hung(BaseException):  # never an OSError a reader would catch
    pass


@contextlib.contextmanager
def _within(seconds: int) -> Iterator[None]:
    def hung(*_):
        raise _Hung("a read blocked")

    previous = signal.signal(signal.SIGALRM, hung)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


# 1. P1: the demo key checks the Seal key's slot, and each slot the other's.


def test_the_demo_key_checks_the_seal_keys_slot_before_binding(tmp_path: Path):
    home = tmp_path / "seal"
    load_or_create_private_key(home, demo=False)
    keys.key_dir(home / DEMO_KEY_DIR).mkdir(parents=True)
    shutil.copyfile(_pem(home), _pem(home / DEMO_KEY_DIR))
    _pem(home / DEMO_KEY_DIR).chmod(0o600)
    with pytest.raises(ValueError):
        demo_signer_for(home)
    assert not _role(home / DEMO_KEY_DIR).exists()


def test_an_ordinary_key_checks_the_demo_slot_beside_it(tmp_path: Path):
    data = tmp_path / "worker"
    demo = load_or_create_private_key(data / DEMO_KEY_DIR, demo=True)
    keys.key_dir(data).mkdir(parents=True)
    shutil.copyfile(_pem(data / DEMO_KEY_DIR), _pem(data))
    with pytest.raises(ValueError):
        bind_key_role(data, demo, demo=False)
    assert not _role(data).exists()


# 2. P1: a generated key reached through a symlink is bound beside its target.


@_POSIX
def test_two_homes_linking_one_key_share_its_first_binding(tmp_path: Path):
    shared = _write_pem(
        tmp_path / "shared" / "ed25519.pem", keys.Ed25519PrivateKey.generate()
    )
    one, two = tmp_path / "one", tmp_path / "two"
    for home in (one, two):
        keys.key_dir(home).mkdir(parents=True)
        _pem(home).symlink_to(shared)
    load_or_create_private_key(one, demo=False)
    record = json.loads((shared.parent / "ed25519.role.json").read_text())
    assert record["demo"] is False
    with pytest.raises(ValueError):
        load_or_create_private_key(two, demo=True)
    assert not _role(two).exists()


@_PERMS
def test_a_linked_key_whose_target_cannot_take_a_record_is_refused(
    tmp_path: Path,
):
    shared = _write_pem(
        tmp_path / "shared" / "ed25519.pem", keys.Ed25519PrivateKey.generate()
    )
    home = tmp_path / "home"
    keys.key_dir(home).mkdir(parents=True)
    _pem(home).symlink_to(shared)
    shared.parent.chmod(0o500)
    try:
        with pytest.raises(ValueError):
            load_or_create_private_key(home, demo=False)
    finally:
        shared.parent.chmod(0o700)
    assert not _role(home).exists()


# 3. P1: an unrelated ``..`` keeps the symlinks written after it.


@_POSIX
def test_a_dot_dot_before_an_alias_keeps_the_archive_beside_the_alias(
    tmp_path: Path,
):
    root, target = tmp_path / "root", tmp_path / "elsewhere" / "deep" / "target"
    (root / "subdir").mkdir(parents=True)
    key = keys.Ed25519PrivateKey.generate()
    _write_pem(target / "key.pem", key)
    (root / "alias").symlink_to(target)
    remember_issuer(root, key, demo=True)
    _refused(f"file:{root}/subdir/../alias/key.pem", tmp_path / "seal")


@_POSIX
def test_a_data_dir_after_a_dot_dot_keeps_the_archive_above_its_alias(
    tmp_path: Path,
):
    root, data = tmp_path / "root", tmp_path / "elsewhere" / "deep" / "data"
    (root / "subdir").mkdir(parents=True)
    key = load_or_create_private_key(data)
    (root / "alias").symlink_to(data)
    remember_issuer(root, key, demo=True)
    with pytest.raises(ValueError):
        load_or_create_private_key(Path(f"{root}/subdir/../alias"), demo=False)
    assert not _role(data).exists()


# 4. P1: the key's directory, parent and grandparent stay open until read.


@_POSIX
def test_a_directory_swapped_after_the_key_is_read_cannot_skip_the_archive_above(
    tmp_path: Path, monkeypatch
):
    site, twin = tmp_path / "site", tmp_path / "twin"
    demo = keys.Ed25519PrivateKey.generate()
    _write_pem(site / "a" / "ed25519.pem", demo)
    _write_pem(twin / "a" / "ed25519.pem", demo)
    remember_issuer(site, demo, demo=True)
    real_load = serialization.load_pem_private_key

    def load_then_swap(*args, **kwargs):
        loaded = real_load(*args, **kwargs)
        if site.exists() and twin.exists():
            os.rename(site, tmp_path / "old")
            os.rename(twin, site)
        return loaded

    monkeypatch.setattr(serialization, "load_pem_private_key", load_then_swap)
    _refused(f"file:{site / 'a' / 'ed25519.pem'}", tmp_path / "seal")


@_POSIX
def test_a_generated_key_swapped_after_loading_cannot_skip_the_archive_above(
    tmp_path: Path, monkeypatch
):
    home, twin = tmp_path / "home", tmp_path / "twin"
    demo = load_or_create_private_key(home)
    remember_issuer(home, demo, demo=True)
    keys.key_dir(twin).mkdir(parents=True)
    shutil.copyfile(_pem(home), _pem(twin))
    _pem(twin).chmod(0o600)
    real_load = serialization.load_pem_private_key

    def load_then_swap(*args, **kwargs):
        loaded = real_load(*args, **kwargs)
        if home.exists() and twin.exists():
            os.rename(home, tmp_path / "old")
            os.rename(twin, home)
        return loaded

    monkeypatch.setattr(serialization, "load_pem_private_key", load_then_swap)
    with pytest.raises(ValueError):
        load_or_create_private_key(home, demo=False)
    assert not _role(home).exists()


# 5. P2: a ``..`` after a missing name or a file is refused, as the OS does.


@_POSIX
@pytest.mark.parametrize("before", ["missing", "regular-file"])
def test_a_dot_dot_after_no_directory_is_unavailable(tmp_path: Path, before):
    _write_pem(tmp_path / "name", keys.Ed25519PrivateKey.generate())
    if before == "regular-file":
        (tmp_path / before).write_text("not a directory")
    with pytest.raises(KeyUnavailable) as caught:
        resolve_signer(f"file:{tmp_path}/{before}/../name", home=tmp_path / "seal")
    assert caught.value.code == "key_unavailable"


# 6. P2: no key, role or issuer file read waits on a FIFO.


@_POSIX
def test_a_fifo_as_the_homes_role_record_is_refused_at_once(tmp_path: Path):
    home = tmp_path / "seal"
    load_or_create_private_key(home)
    os.mkfifo(_role(home), 0o600)
    with _within(5), pytest.raises(KeyUnavailable) as caught:
        resolve_signer("generated", home=home)
    assert caught.value.code == "key_role_conflict"


@_POSIX
def test_a_fifo_as_an_issuer_record_is_refused_at_once(tmp_path: Path):
    home = tmp_path / "seal"
    key = load_or_create_private_key(home)
    record = keys._issuer_path(home, fingerprint_of(key.public_key()))
    record.parent.mkdir(parents=True)
    os.mkfifo(record, 0o600)
    with _within(5), pytest.raises(ValueError):
        load_or_create_private_key(home, demo=False)
    assert not _role(home).exists()


@_POSIX
def test_a_fifo_as_the_generated_key_is_refused_at_once(tmp_path: Path):
    home = tmp_path / "seal"
    keys.key_dir(home).mkdir(parents=True)
    os.mkfifo(_pem(home), 0o600)
    with _within(5), pytest.raises(ValueError):
        load_or_create_private_key(home)
    with _within(5), pytest.raises(KeyUnavailable):
        resolve_signer("generated", home=home)


# 7. P2: a key in a directory one may only search still opens and is checked.


@_PERMS
def test_a_key_in_a_search_only_directory_still_signs(tmp_path: Path):
    from openadapt_flow.seal_keys import create_key

    site = tmp_path / "site"
    created = create_key(f"file:{site / 'seal.pem'}")
    site.chmod(0o100)
    try:
        signer = resolve_signer(f"file:{site / 'seal.pem'}", home=tmp_path / "seal")
    finally:
        site.chmod(0o700)
    assert signer.key_id == created.key_id


@_PERMS
def test_a_search_only_directory_still_has_its_role_record_read(tmp_path: Path):
    site = tmp_path / "site"
    key = keys.Ed25519PrivateKey.generate()
    _write_pem(site / "ed25519.pem", key)
    (site / "ed25519.role.json").write_text(
        json.dumps({"public_key_hex": _hex(key), "demo": True}), "ascii"
    )
    site.chmod(0o100)
    try:
        _refused(f"file:{site / 'ed25519.pem'}", tmp_path / "seal")
    finally:
        site.chmod(0o700)
