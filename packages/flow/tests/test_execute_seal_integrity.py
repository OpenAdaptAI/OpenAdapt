"""Stored seals are validated before they are served, and the key files are
published so no reader ever sees a wrong, empty or world-readable key."""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import threading
import time
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from openadapt_flow.execute import keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    fingerprint_of,
    load_or_create_private_key,
)
from openadapt_flow.mockmed.execute_seed import mockmed_admissions  # noqa: E402

from .test_execute_demo_key import (  # noqa: E402
    REAL_ENVIRONMENT,
    _real_admission,
    _seal,
    _verified,
)
from .test_execute_ref import _client  # noqa: E402


@pytest.mark.parametrize(
    "stored",
    [[], {}, {"issuer_key_fingerprint": "incomplete"}, "not json"],
    ids=["list", "empty", "incomplete", "invalid-json"],
)
def test_a_corrupt_seal_page_is_seal_unavailable(tmp_path: Path, stored: Any):
    """/seals/{id} validates like /receipt: 409, never a 500."""
    client, _ = _client(tmp_path)
    seal = _seal(client, "caller_key_sealpage01")
    path = tmp_path / "executions" / seal.receipt["execution_id"] / "seal.json"
    path.write_text(
        stored if isinstance(stored, str) else json.dumps(stored), encoding="utf-8"
    )
    for query in ("?format=json", ""):
        page = client.get(f"/seals/{seal.receipt['receipt_id']}{query}")
        assert page.status_code == 409
        assert page.json()["error"] == "seal_unavailable"
        assert "X-OpenAdapt-Issuer-Fingerprint" not in page.headers


def test_another_runs_seal_never_names_this_receipts_issuer(tmp_path: Path):
    """B's seal beside demo run A's receipt: A's receipt is refused."""

    def runner(admission, request, run_dir):
        return _verified(request, demo_app=False)

    client, store = _client(
        tmp_path,
        seed_admissions=(*mockmed_admissions(), _real_admission()),
        runner=runner,
    )
    demo = _seal(client, "caller_key_swapdemo01")
    real = _seal(client, "caller_key_swapreal01", environment_id=REAL_ENVIRONMENT)
    assert demo.issuer_key_fingerprint == store.demo_fingerprint
    assert real.issuer_key_fingerprint == store.fingerprint
    a = tmp_path / "executions" / demo.receipt["execution_id"]
    b = tmp_path / "executions" / real.receipt["execution_id"]
    url = f"/v1/executions/{demo.receipt['execution_id']}/receipt"
    assert client.get(url).status_code == 200
    shutil.copyfile(b / "seal.json", a / "seal.json")
    response = client.get(url)
    assert response.status_code == 409
    assert response.json()["error"] == "seal_unavailable"
    assert store.fingerprint not in response.headers.values()


def test_the_private_key_is_created_owner_only(tmp_path: Path, monkeypatch):
    """Created 0600 under umask 022, not widened then narrowed by chmod."""
    monkeypatch.setattr(keys.os, "chmod", lambda *a, **k: None)
    old = os.umask(0o022)
    try:
        load_or_create_private_key(tmp_path)
    finally:
        os.umask(old)
    path = tmp_path / "keys" / "ed25519.pem"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_publisher_stopped_after_losing_leaves_no_public_half(
    tmp_path: Path, monkeypatch
):
    """The private key is published first; a loser never writes its .pub."""
    winner = keys.Ed25519PrivateKey.generate()
    real_publish = keys._publish_exclusive

    def lose_then_stop(path: Path, data: bytes, *, mode: int) -> bool:
        pem = winner.private_bytes(
            encoding=keys.serialization.Encoding.PEM,
            format=keys.serialization.PrivateFormat.PKCS8,
            encryption_algorithm=keys.serialization.NoEncryption(),
        )
        assert real_publish(path, pem, mode=mode)  # the winner, mid-race
        raise KeyboardInterrupt  # this caller stops right after losing

    monkeypatch.setattr(keys, "_publish_exclusive", lose_then_stop)
    with pytest.raises(KeyboardInterrupt):
        load_or_create_private_key(tmp_path)
    pub = tmp_path / "keys" / "ed25519.pub"
    assert not pub.exists() or pub.read_bytes() == keys._pub_line(winner)
    monkeypatch.undo()
    loaded = load_or_create_private_key(tmp_path)
    assert fingerprint_of(loaded.public_key()) == fingerprint_of(winner.public_key())
    assert pub.read_bytes() == keys._pub_line(winner)


@pytest.mark.parametrize("state", ["missing", "wrong"])
def test_loading_rewrites_a_missing_or_wrong_public_half(tmp_path: Path, state):
    key = load_or_create_private_key(tmp_path)
    pub = tmp_path / "keys" / "ed25519.pub"
    if state == "missing":
        pub.unlink()
    else:
        pub.write_bytes(keys._pub_line(keys.Ed25519PrivateKey.generate()))
    load_or_create_private_key(tmp_path)
    assert pub.read_bytes() == keys._pub_line(key)


def _no_hard_links(monkeypatch) -> list[int]:
    """os.link raises ENOTSUP; record each size the final key is opened at."""
    sizes: list[int] = []
    real_open = os.open

    def link(src, dst, *a, **k):
        raise OSError(errno.ENOTSUP, "hard links unsupported")

    def watch_open(path, flags, *a, **k):
        fd = real_open(path, flags, *a, **k)
        if Path(path).name == "ed25519.pem":
            sizes.append(os.fstat(fd).st_size)
        return fd

    monkeypatch.setattr(keys.os, "link", link)
    monkeypatch.setattr(keys.os, "open", watch_open)
    return sizes


def test_without_hard_links_the_key_never_exists_empty(tmp_path: Path, monkeypatch):
    sizes = _no_hard_links(monkeypatch)
    key = load_or_create_private_key(tmp_path)
    final = tmp_path / "keys" / "ed25519.pem"
    assert 0 not in sizes
    assert keys._load(final).public_key().public_bytes_raw() == (
        key.public_key().public_bytes_raw()
    )
    assert not list(final.parent.glob("*.publish.lock"))
    assert not list(final.parent.glob("*.tmp"))


def test_without_hard_links_racing_publishers_agree(tmp_path: Path, monkeypatch):
    """The lock directory lets exactly one full key in; the rest lose."""
    _no_hard_links(monkeypatch)
    final = tmp_path / "ed25519.pem"
    results: dict[int, bool] = {}
    barrier = threading.Barrier(8)

    def publish(n: int) -> None:
        barrier.wait()
        results[n] = keys._publish_exclusive(final, b"key-%d" % n, mode=0o600)

    threads = [threading.Thread(target=publish, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [n for n, won in results.items() if won]
    assert len(winners) == 1
    assert final.read_bytes() == b"key-%d" % winners[0]
    assert not (tmp_path / "ed25519.pem.publish.lock").exists()


def test_a_stale_publish_lock_is_cleared(tmp_path: Path, monkeypatch):
    _no_hard_links(monkeypatch)
    final = tmp_path / "ed25519.pem"
    lock = tmp_path / "ed25519.pem.publish.lock"
    lock.mkdir()
    stale = time.time() - 3600  # an hour: left by a crashed publisher
    os.utime(lock, (stale, stale))
    assert keys._publish_exclusive(final, b"key", mode=0o600)
    assert final.read_bytes() == b"key"
    assert not lock.exists()
