"""Codex R36: a configured key file is checked for its role like a
generated key; first role binding refuses an issuer archive it cannot read;
how the caller spells the key directory never changes which archive is
checked; a refused key is a per-run error in the on-prem sweep."""

from __future__ import annotations

import json
import os
import stat
import sys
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
    ENV_KEY_FILE,
    KeyUnavailable,
    resolve_signer,
)

from .test_execute_key_role_r35 import _legacy_demo_key, _role  # noqa: E402

_POSIX_PERMS = pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions enforced",
)


def _demo_pem(home: Path) -> Path:
    return keys.key_dir(home / DEMO_KEY_DIR) / "ed25519.pem"


def _this_computer_ids(home: Path, pem: Path) -> set[str]:
    from openadapt_flow.receipt_record import local_registry

    registry = local_registry(home, env={ENV_KEY_FILE: str(pem)})
    return {k.key_id for k in registry if k.role == "this_computer"}


# 1. P1: a configured key file gets the role check too.


def test_a_demo_pem_configured_as_the_seal_key_is_refused(tmp_path: Path):
    from openadapt_flow.offline_seal import demo_signer_for

    demo = demo_signer_for(tmp_path)
    pem = _demo_pem(tmp_path)
    with pytest.raises(KeyUnavailable) as caught:
        resolve_signer(f"file:{pem}", home=tmp_path)
    assert caught.value.code == "key_role_conflict"
    assert demo.key_id not in _this_computer_ids(tmp_path, pem)


def test_a_legacy_demo_pem_archived_under_the_seal_home_is_refused(tmp_path: Path):
    far = tmp_path / "a" / "b" / "c" / "d"  # beyond the walk up from the file
    key = load_or_create_private_key(far)
    remember_issuer(tmp_path, key, demo=True)
    pem = keys.key_dir(far) / "ed25519.pem"
    # No record there: the home's keys dir is read up to the home's parent.
    resolve_signer(f"file:{pem}", home=tmp_path / "x" / "seal")
    with pytest.raises(KeyUnavailable):
        resolve_signer(f"file:{pem}", home=tmp_path)


def test_a_legacy_demo_pem_archived_above_its_directory_is_refused(tmp_path):
    key = load_or_create_private_key(tmp_path / "elsewhere")
    remember_issuer(tmp_path, key, demo=True)
    pem = keys.key_dir(tmp_path / "elsewhere") / "ed25519.pem"
    with pytest.raises(KeyUnavailable):
        resolve_signer(f"file:{pem}", home=tmp_path / "seal")


def test_a_demo_pem_named_by_a_relative_path_is_refused(tmp_path, monkeypatch):
    from openadapt_flow.offline_seal import demo_signer_for

    demo_signer_for(tmp_path)
    monkeypatch.chdir(keys.key_dir(tmp_path / DEMO_KEY_DIR))
    with pytest.raises(KeyUnavailable):
        resolve_signer("file:ed25519.pem", home=tmp_path / "seal")


def test_a_damaged_role_record_beside_a_key_file_is_refused(tmp_path: Path):
    key = load_or_create_private_key(tmp_path)
    _role(tmp_path).write_text("{not json", encoding="ascii")
    pem = keys.key_dir(tmp_path) / "ed25519.pem"
    with pytest.raises(KeyUnavailable):
        resolve_signer(f"file:{pem}", home=tmp_path / "seal")
    assert fingerprint_of(key.public_key())


@_POSIX_PERMS
def test_a_read_only_key_file_with_no_conflict_still_signs(tmp_path: Path):
    from openadapt_flow.seal_keys import create_key

    site = tmp_path / "etc" / "openadapt"
    created = create_key(f"file:{site / 'seal.pem'}")
    (site / "seal.pem").chmod(stat.S_IRUSR)
    site.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        signer = resolve_signer(f"file:{site / 'seal.pem'}", home=tmp_path / "seal")
        assert signer.key_id == created.key_id
        assert sorted(os.listdir(site)) == ["seal.pem"]
        assert created.key_id in _this_computer_ids(
            tmp_path / "seal", site / "seal.pem"
        )
    finally:
        site.chmod(0o700)


# 2. P1: an archive first binding cannot read is refused, never absent.


def _break_archive(a: Path, key: keys.Ed25519PrivateKey, how: str) -> None:
    path = keys._issuer_path(a, fingerprint_of(key.public_key()))
    if how == "malformed":
        path.write_text("{not json", encoding="ascii")
    elif how == "duplicate":
        hex_key = keys._pub_line(key).decode("ascii").strip()
        path.write_text(
            f'{{"demo": true, "demo": false, "public_key_hex": "{hex_key}"}}\n',
            encoding="ascii",
        )
    elif how == "schema":
        path.write_text(json.dumps({"demo": "yes"}), encoding="ascii")
    elif how == "issuers_is_a_file":
        for child in path.parent.iterdir():
            child.unlink()
        path.parent.rmdir()
        path.parent.write_text("", encoding="ascii")


@pytest.mark.parametrize(
    "how", ["malformed", "duplicate", "schema", "issuers_is_a_file"]
)
def test_first_binding_refuses_a_damaged_parent_archive(tmp_path: Path, how: str):
    a = tmp_path / "a"
    demo_key = _legacy_demo_key(a)
    _break_archive(a, demo_key, how)
    with pytest.raises(ValueError):
        bind_key_role(a / DEMO_KEY_DIR, demo_key, demo=False)
    assert not _role(a / DEMO_KEY_DIR).exists()


@_POSIX_PERMS
def test_first_binding_refuses_an_unreadable_parent_archive(tmp_path: Path):
    a = tmp_path / "a"
    demo_key = _legacy_demo_key(a)
    path = keys._issuer_path(a, fingerprint_of(demo_key.public_key()))
    path.chmod(0)
    try:
        with pytest.raises(ValueError):
            bind_key_role(a / DEMO_KEY_DIR, demo_key, demo=False)
    finally:
        path.chmod(0o644)
    assert not _role(a / DEMO_KEY_DIR).exists()


def test_first_binding_with_no_archive_still_works(tmp_path: Path):
    key = load_or_create_private_key(tmp_path / "fresh", demo=False)
    assert json.loads(_role(tmp_path / "fresh").read_text("ascii"))["demo"] is False
    assert key is not None


# 3. P1: the parent archive is found however the key directory is spelled.


def test_a_relative_key_dir_finds_the_parent_archive(tmp_path, monkeypatch):
    a = tmp_path / "a"
    demo_key = _legacy_demo_key(a)
    monkeypatch.chdir(a / DEMO_KEY_DIR)
    with pytest.raises(ValueError):
        bind_key_role(Path("."), demo_key, demo=False)
    with pytest.raises(ValueError):
        load_or_create_private_key(Path("."), demo=False)
    assert not _role(a / DEMO_KEY_DIR).exists()


# 4. P2: a refused generated key is one per-run error, not a crashed sweep.


def test_a_demo_bound_seal_home_is_a_per_run_error(tmp_path: Path):
    from openadapt_flow.offline_seal import signer_for
    from openadapt_flow.onprem_service import seal_unsealed_runs

    home = tmp_path / "seal"
    load_or_create_private_key(home, demo=True)
    run = tmp_path / "runs" / "r1"
    run.mkdir(parents=True)
    (run / "report.json").write_text(
        json.dumps({"run_id": "r1", "execution_outcome": "VERIFIED"})
    )
    assert seal_unsealed_runs(tmp_path / "runs", home) == (
        0,
        ["r1: key_role_conflict"],
    )
    from openadapt_flow.offline_seal import LocalSealError

    with pytest.raises(LocalSealError) as caught:
        signer_for(home, spec="generated")
    assert caught.value.code == "key_role_conflict"
