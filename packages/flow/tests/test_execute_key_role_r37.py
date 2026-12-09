"""Codex R37: only a whole, valid role record naming another key is
another key's; a symlink to nothing is never an absent record; a key
directory reached through a symlink is checked on both sides; the demo key
is refused as the Seal key from any source; a configured key file is read
from the path whose directory was checked; ``packages/flow`` type-checks."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from openadapt_flow.execute import keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    DEMO_KEY_DIR,
    bind_key_role,
    fingerprint_of,
    load_or_create_private_key,
    remember_issuer,
)
from openadapt_flow.seal_keys import (  # noqa: E402
    ENV_KEY,
    KeyUnavailable,
    resolve_signer,
)

from .test_execute_key_role_r35 import _legacy_demo_key, _role  # noqa: E402

_SYMLINKS = pytest.mark.skipif(sys.platform == "win32", reason="needs symlinks")


def _pem(directory: Path) -> Path:
    return keys.key_dir(directory) / "ed25519.pem"


def _hex(key: keys.Ed25519PrivateKey) -> str:
    return keys._pub_line(key).decode("ascii").strip()


def _this_computer_ids(home: Path, env: dict[str, str]) -> set[str]:
    from openadapt_flow.receipt_record import local_registry

    return {
        k.key_id for k in local_registry(home, env=env) if k.role == "this_computer"
    }


# 1. P1: a damaged role record beside a key file is refused, never another key's.


@pytest.mark.parametrize(
    "record",
    [
        {"public_key_hex": None, "demo": True},
        {"public_key_hex": "", "demo": True},
        {"public_key_hex": "zz", "demo": False},
        {"public_key_hex": "ab" * 31, "demo": False},
        {"public_key_hex": 7, "demo": False},
        {"demo": True},
    ],
)
def test_a_schema_invalid_role_record_beside_a_key_file_is_refused(
    tmp_path: Path, record: dict
):
    load_or_create_private_key(tmp_path)
    _role(tmp_path).write_text(json.dumps(record), encoding="ascii")
    with pytest.raises(KeyUnavailable) as caught:
        resolve_signer(f"file:{_pem(tmp_path)}", home=tmp_path / "seal")
    assert caught.value.code == "key_role_conflict"


def test_a_role_record_with_another_keys_bad_role_is_refused(tmp_path: Path):
    load_or_create_private_key(tmp_path)
    other = keys.Ed25519PrivateKey.generate()
    _role(tmp_path).write_text(
        json.dumps({"public_key_hex": _hex(other), "demo": "yes"}), encoding="ascii"
    )
    with pytest.raises(KeyUnavailable):
        resolve_signer(f"file:{_pem(tmp_path)}", home=tmp_path / "seal")


def test_a_valid_role_record_for_another_key_is_that_keys(tmp_path: Path):
    key = load_or_create_private_key(tmp_path)
    other = keys.Ed25519PrivateKey.generate()
    _role(tmp_path).write_text(
        json.dumps({"public_key_hex": _hex(other), "demo": True}), encoding="ascii"
    )
    signer = resolve_signer(f"file:{_pem(tmp_path)}", home=tmp_path / "seal")
    assert signer.public_raw().hex() == _hex(key)


# 2. P1: a symlink to nothing is a record that cannot be read.


@_SYMLINKS
@pytest.mark.parametrize("what", ["issuers", "record"])
def test_first_binding_refuses_a_dangling_archive_symlink(tmp_path: Path, what):
    a = tmp_path / "a"
    key = load_or_create_private_key(a / DEMO_KEY_DIR)
    record = keys._issuer_path(a, fingerprint_of(key.public_key()))
    if what == "issuers":
        record.parent.symlink_to(tmp_path / "gone")
    else:
        record.parent.mkdir(parents=True)
        record.symlink_to(tmp_path / "gone.json")
    with pytest.raises(ValueError):
        bind_key_role(a / DEMO_KEY_DIR, key, demo=False)
    assert not _role(a / DEMO_KEY_DIR).exists()


@_SYMLINKS
def test_a_dangling_role_record_symlink_is_refused(tmp_path: Path):
    key = load_or_create_private_key(tmp_path)
    _role(tmp_path).symlink_to(tmp_path / "gone.json")
    with pytest.raises(KeyUnavailable):
        resolve_signer(f"file:{_pem(tmp_path)}", home=tmp_path / "seal")
    with pytest.raises(ValueError):
        bind_key_role(tmp_path, key, demo=False)
    assert _role(tmp_path).is_symlink()


# 3. P1: a key directory reached through a symlink is checked on both sides.


@_SYMLINKS
def test_a_symlinked_keys_dir_finds_the_archive_beside_the_link(tmp_path: Path):
    a, v = tmp_path / "a", tmp_path / "v"
    key = load_or_create_private_key(v)
    a.mkdir()
    keys.key_dir(a).symlink_to(keys.key_dir(v))
    remember_issuer(a, key, demo=True)
    with pytest.raises(ValueError):
        bind_key_role(a, key, demo=False)
    with pytest.raises(ValueError):
        load_or_create_private_key(a, demo=False)
    assert not _role(v).exists()


@_SYMLINKS
def test_a_symlinked_keys_dir_finds_the_archive_beside_the_target(tmp_path):
    a, v = tmp_path / "a", tmp_path / "v"
    key = load_or_create_private_key(v)
    a.mkdir()
    keys.key_dir(a).symlink_to(keys.key_dir(v))
    remember_issuer(v, key, demo=True)
    with pytest.raises(ValueError):
        bind_key_role(a, key, demo=False)


def test_a_relative_key_dir_still_finds_the_parent_archive(tmp_path, monkeypatch):
    a = tmp_path / "a"
    demo_key = _legacy_demo_key(a)
    monkeypatch.chdir(a / DEMO_KEY_DIR)
    with pytest.raises(ValueError):
        bind_key_role(Path("."), demo_key, demo=False)


# 4. P1: the demo key is refused as the Seal key from any source.


def _copy_demo_pem(home: Path, site: Path) -> Path:
    site.mkdir(parents=True)
    pem = site / "seal.pem"
    shutil.copyfile(_pem(home / DEMO_KEY_DIR), pem)
    pem.chmod(0o600)
    return pem


def test_the_demo_key_copied_to_a_key_file_is_refused(tmp_path: Path):
    from openadapt_flow.offline_seal import demo_signer_for

    home = tmp_path / "seal"
    demo = demo_signer_for(home)
    pem = _copy_demo_pem(home, tmp_path / "etc" / "openadapt")
    with pytest.raises(KeyUnavailable) as caught:
        resolve_signer(f"file:{pem}", home=home)
    assert caught.value.code == "key_role_conflict"
    assert demo.key_id not in _this_computer_ids(home, {ENV_KEY: f"file:{pem}"})


@pytest.fixture
def fake_keyring(monkeypatch):
    store: dict[tuple[str, str], str] = {}
    mod = types.ModuleType("keyring")
    mod.get_password = lambda service, name: store.get((service, name))  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "keyring", mod)
    return store


def test_the_demo_key_in_the_keychain_is_refused(tmp_path: Path, fake_keyring):
    from openadapt_flow.offline_seal import demo_signer_for
    from openadapt_flow.seal_keys import KEYCHAIN_SERVICE

    home = tmp_path / "seal"
    demo = demo_signer_for(home)
    fake_keyring[(KEYCHAIN_SERVICE, "site")] = _pem(home / DEMO_KEY_DIR).read_text()
    with pytest.raises(KeyUnavailable) as caught:
        resolve_signer("keychain:site", home=home)
    assert caught.value.code == "key_role_conflict"
    assert demo.key_id not in _this_computer_ids(home, {ENV_KEY: "keychain:site"})


def test_a_damaged_demo_role_record_refuses_a_keychain_key(tmp_path, fake_keyring):
    from cryptography.hazmat.primitives import serialization

    from openadapt_flow.seal_keys import KEYCHAIN_SERVICE

    home = tmp_path / "seal"
    load_or_create_private_key(home / DEMO_KEY_DIR)
    _role(home / DEMO_KEY_DIR).write_text('{"public_key_hex": null}', "ascii")
    pem = keys.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    fake_keyring[(KEYCHAIN_SERVICE, "site")] = pem.decode("ascii")
    with pytest.raises(KeyUnavailable):
        resolve_signer("keychain:site", home=home)


def test_an_ordinary_keychain_key_beside_the_demo_key_signs(tmp_path, fake_keyring):
    from cryptography.hazmat.primitives import serialization

    from openadapt_flow.offline_seal import demo_signer_for
    from openadapt_flow.seal_keys import KEYCHAIN_SERVICE

    home = tmp_path / "seal"
    demo_signer_for(home)
    key = keys.Ed25519PrivateKey.generate()
    fake_keyring[(KEYCHAIN_SERVICE, "site")] = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    signer = resolve_signer("keychain:site", home=home)
    assert signer.key_id in _this_computer_ids(home, {ENV_KEY: "keychain:site"})
    assert resolve_signer("generated", home=home).key_id != signer.key_id


# 5. P1: the key file read is the one whose directory was checked.


@_SYMLINKS
def test_a_key_file_symlink_swapped_after_loading_cannot_skip_the_check(
    tmp_path: Path, monkeypatch
):
    from cryptography.hazmat.primitives import serialization

    load_or_create_private_key(tmp_path / "x", demo=True)  # the demo key
    load_or_create_private_key(tmp_path / "y")  # a key with no role anywhere
    link = tmp_path / "seal.pem"
    link.symlink_to(_pem(tmp_path / "x"))
    real_load = serialization.load_pem_private_key

    def load_then_swap(*args, **kwargs):
        key = real_load(*args, **kwargs)
        link.unlink()
        link.symlink_to(_pem(tmp_path / "y"))
        return key

    monkeypatch.setattr(serialization, "load_pem_private_key", load_then_swap)
    with pytest.raises(KeyUnavailable) as caught:
        resolve_signer(f"file:{link}", home=tmp_path / "seal")
    assert caught.value.code == "key_role_conflict"


@_SYMLINKS
def test_a_key_file_reached_through_a_symlink_keeps_its_label(tmp_path: Path):
    key = load_or_create_private_key(tmp_path / "y")
    link = tmp_path / "seal.pem"
    link.symlink_to(_pem(tmp_path / "y"))
    signer = resolve_signer(f"file:{link}", home=tmp_path / "seal")
    assert signer.public_raw().hex() == _hex(key)
    assert signer.describe() == f"file:{link}"


# 6. P2: packages/flow type-checks; these two modules were its only errors.


def test_the_key_modules_type_check():
    pytest.importorskip("mypy")
    flow = Path(__file__).resolve().parents[1]
    env = {**os.environ, "MYPYPATH": str(flow.parent / "types")}
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--cache-dir=/dev/null" if os.name != "nt" else "--cache-dir=nul",
            "--follow-imports=silent",
            "openadapt_flow/seal_keys.py",
            "openadapt_flow/execute/keys.py",
        ],
        cwd=flow,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
