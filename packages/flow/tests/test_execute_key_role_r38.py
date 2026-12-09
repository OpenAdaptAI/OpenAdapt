"""Codex R38: role records compare decoded keys; a key directory reached
through a symlink finds the archive two levels above its target; every
signer source consults the same role records, a symlinked generated key's
own directory included, before anything is published; a configured path is
resolved as the OS opens it; the key file and the role record beside it
come from one directory; JSON constants are refused; a key path that is no
regular file stops with ``KeyUnavailable``."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from cryptography.hazmat.primitives import serialization  # noqa: E402

from openadapt_flow.execute import keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    DEMO_KEY_DIR,
    archived_issuer,
    bind_key_role,
    fingerprint_of,
    load_or_create_private_key,
    remember_issuer,
)
from openadapt_flow.seal_keys import KeyUnavailable, resolve_signer  # noqa: E402

from .test_execute_key_role_r35 import _role  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")


def _pem(directory: Path) -> Path:
    return keys.key_dir(directory) / "ed25519.pem"


def _hex(key: keys.Ed25519PrivateKey) -> str:
    return keys._pub_line(key).decode("ascii").strip()


def _write_pem(path: Path, key: keys.Ed25519PrivateKey) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)
    return path


def _refused(spec: str, home: Path) -> None:
    with pytest.raises(KeyUnavailable) as caught:
        resolve_signer(spec, home=home)
    assert caught.value.code == "key_role_conflict"


# 1. P1: one key spelled in upper-case hex is still this key.


def test_an_upper_case_role_record_for_this_key_is_this_keys(tmp_path: Path):
    key = load_or_create_private_key(tmp_path)
    _role(tmp_path).write_text(
        json.dumps({"public_key_hex": _hex(key).upper(), "demo": True}), "ascii"
    )
    _refused(f"file:{_pem(tmp_path)}", tmp_path / "seal")


# 2. P1: a symlinked keys dir finds the archive two levels above its target.


@_POSIX
def test_a_symlinked_keys_dir_finds_the_archive_above_the_targets_parent(
    tmp_path: Path,
):
    a, v = tmp_path / "a", tmp_path / "v"
    key = load_or_create_private_key(v / DEMO_KEY_DIR)
    remember_issuer(v, key, demo=True)
    with pytest.raises(ValueError):  # bound directly, ``v/issuers`` is found
        bind_key_role(v / DEMO_KEY_DIR, key, demo=False)
    a.mkdir()
    keys.key_dir(a).symlink_to(keys.key_dir(v / DEMO_KEY_DIR))
    with pytest.raises(ValueError):
        bind_key_role(a, key, demo=False)
    assert not _role(v / DEMO_KEY_DIR).exists()


# 3. P1: every source consults the same records, before anything is written.


def test_a_key_file_bound_demo_in_the_seal_homes_keys_dir_is_refused(
    tmp_path: Path,
):
    home = tmp_path / "seal"
    key = load_or_create_private_key(home, demo=True)
    pem = tmp_path / "etc" / "seal.pem"
    pem.parent.mkdir()
    shutil.copyfile(_pem(home), pem)
    pem.chmod(0o600)
    _refused(f"file:{pem}", home)
    assert json.loads(_role(home).read_text())["public_key_hex"] == _hex(key)


@_POSIX
def test_a_symlinked_generated_key_checks_its_own_directory(tmp_path: Path):
    home, x = tmp_path / "seal", tmp_path / "x"
    load_or_create_private_key(x, demo=True)
    keys.key_dir(home).mkdir(parents=True)
    _pem(home).symlink_to(_pem(x))
    _refused("generated", home)
    assert not _role(home).exists()
    with pytest.raises(ValueError):
        load_or_create_private_key(home, demo=False)
    assert not _role(home).exists()


def test_a_refused_generated_key_leaves_no_role_record(tmp_path: Path):
    home = tmp_path / "seal"
    load_or_create_private_key(home / DEMO_KEY_DIR, demo=True)
    keys.key_dir(home).mkdir(parents=True)
    shutil.copyfile(_pem(home / DEMO_KEY_DIR), _pem(home))
    _pem(home).chmod(0o600)
    _refused("generated", home)
    assert not _role(home).exists()


# 4. P1: a configured path is resolved the way the OS opens it.


@_POSIX
def test_a_configured_path_follows_the_symlink_before_dot_dot(tmp_path: Path):
    a, b = tmp_path / "a", tmp_path / "b"
    (b / "sub").mkdir(parents=True)
    a.mkdir()
    (a / "link").symlink_to(b / "sub")
    _write_pem(a / "label", keys.Ed25519PrivateKey.generate())
    wanted = keys.Ed25519PrivateKey.generate()
    _write_pem(b / "label", wanted)
    raw = f"{a}/link/../label"
    with open(raw, "rb") as handle:  # the file the OS opens
        assert handle.read() == (b / "label").read_bytes()
    signer = resolve_signer(f"file:{raw}", home=tmp_path / "seal")
    assert signer.public_raw().hex() == _hex(wanted)


# 5. P1: the key file and the role record beside it come from one directory.


@_POSIX
def test_a_directory_swapped_after_the_key_is_read_cannot_skip_its_role(
    tmp_path: Path, monkeypatch
):
    site, twin = tmp_path / "site", tmp_path / "twin"
    demo = keys.Ed25519PrivateKey.generate()
    _write_pem(site / "ed25519.pem", demo)
    _write_pem(twin / "ed25519.pem", demo)
    (site / "ed25519.role.json").write_text(
        json.dumps({"public_key_hex": _hex(demo), "demo": True}), "ascii"
    )
    real_load = serialization.load_pem_private_key

    def load_then_swap(*args, **kwargs):
        loaded = real_load(*args, **kwargs)
        os.rename(site, tmp_path / "old")
        os.rename(twin, site)
        return loaded

    monkeypatch.setattr(serialization, "load_pem_private_key", load_then_swap)
    _refused(f"file:{site / 'ed25519.pem'}", tmp_path / "seal")


# 6. P2: bare NaN and Infinity are not JSON.


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_a_role_record_holding_a_json_constant_is_refused(
    tmp_path: Path, constant: str
):
    load_or_create_private_key(tmp_path)
    other = _hex(keys.Ed25519PrivateKey.generate())
    _role(tmp_path).write_text(
        f'{{"public_key_hex": "{other}", "demo": false, "extra": {constant}}}',
        "ascii",
    )
    _refused(f"file:{_pem(tmp_path)}", tmp_path / "seal")


def test_an_issuer_record_holding_a_json_constant_is_refused(tmp_path: Path):
    a = tmp_path / "a"
    key = load_or_create_private_key(a / DEMO_KEY_DIR)
    remember_issuer(a, key, demo=False)
    fingerprint = fingerprint_of(key.public_key())
    record = keys._issuer_path(a, fingerprint)
    record.write_text(
        f'{{"public_key_hex": "{_hex(key)}", "demo": false, "extra": NaN}}', "ascii"
    )
    assert archived_issuer(a, fingerprint) is None
    with pytest.raises(ValueError):
        bind_key_role(a / DEMO_KEY_DIR, key, demo=False)
    assert not _role(a / DEMO_KEY_DIR).exists()


# 7. P2: a key path that is no regular file stops with KeyUnavailable.


def test_a_directory_as_the_key_file_is_unavailable(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(KeyUnavailable) as caught:
        resolve_signer("file:.", home=tmp_path / "seal")
    assert caught.value.code == "key_unavailable"


@_POSIX
def test_a_fifo_as_the_key_file_is_unavailable_at_once(tmp_path: Path):
    fifo = tmp_path / "seal.pem"
    os.mkfifo(fifo, 0o600)

    class Hung(BaseException):  # never an OSError the open would catch
        pass

    def hung(*_):
        raise Hung("opening a FIFO blocked")

    previous = signal.signal(signal.SIGALRM, hung)
    signal.alarm(5)
    try:
        with pytest.raises(KeyUnavailable) as caught:
            resolve_signer(f"file:{fifo}", home=tmp_path / "seal")
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert caught.value.code == "key_unavailable"
