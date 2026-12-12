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

from openadapt_flow.execute import _key_lock, keys  # noqa: E402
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


def _resign(store: Any, directory: Path) -> None:
    """Re-sign an edited seal.json with the key it names, so a test reaches
    the check it is about rather than the signature check."""
    from openadapt_flow.execute.service import seal_receipt

    path = directory / "seal.json"
    seal = json.loads(path.read_text(encoding="utf-8"))
    demo = seal["issuer_key_fingerprint"] == store.demo_fingerprint
    resealed = seal_receipt(
        store._demo_key if demo else store._key,
        seal["receipt"],
        demo=demo,
        execution_id=directory.name,
    )
    path.write_text(json.dumps(resealed.model_dump(mode="json")), encoding="utf-8")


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

    monkeypatch.setattr(_key_lock, "_publish_exclusive", lose_then_stop)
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

    errors: list[BaseException] = []

    def publish(n: int) -> None:
        try:
            barrier.wait()
            results[n] = keys._publish_exclusive(final, b"key-%d" % n, mode=0o600)
        except BaseException as exc:  # a race failure must fail this test
            errors.append(exc)

    threads = [threading.Thread(target=publish, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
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


def test_receipt_is_checked_against_the_body_it_serves(tmp_path: Path, monkeypatch):
    """A swap between reads never pairs A's body with B's seal and issuer."""
    client, store = _client(tmp_path)
    a = _seal(client, "caller_key_snapshot0a")
    b = _seal(client, "caller_key_snapshot0b")
    a_dir = tmp_path / "executions" / a.receipt["execution_id"]
    b_dir = tmp_path / "executions" / b.receipt["execution_id"]
    real_receipt_body = store.receipt_body

    def read_then_swap(execution_id: str, **kwargs: Any):
        receipt = real_receipt_body(execution_id, **kwargs)
        for name in ("receipt.json", "seal.json"):
            shutil.copyfile(b_dir / name, a_dir / name)
        return receipt

    monkeypatch.setattr(store, "receipt_body", read_then_swap)
    response = client.get(f"/v1/executions/{a.receipt['execution_id']}/receipt")
    assert response.status_code == 409
    assert response.json()["error"] == "seal_unavailable"


def test_a_seal_receipt_equal_only_in_python_is_refused(tmp_path: Path):
    """``1`` is not ``true`` in the signed canonical bytes."""
    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_canonical1")
    path = tmp_path / "executions" / seal.receipt["execution_id"] / "seal.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["receipt"]["contracts"]["effect_passed"] is True
    stored["receipt"]["contracts"]["effect_passed"] = 1
    path.write_text(json.dumps(stored), encoding="utf-8")
    _resign(store, path.parent)
    url = f"/v1/executions/{seal.receipt['execution_id']}/receipt"
    response = client.get(url)
    assert response.status_code == 409
    assert response.json()["error"] == "seal_unavailable"
    for query in ("?format=json", ""):
        page = client.get(f"/seals/{seal.receipt['receipt_id']}{query}")
        assert page.status_code == 409


@pytest.mark.parametrize("swap", ["another-run", "empty-receipt"])
def test_a_seal_page_serves_only_this_executions_seal(tmp_path: Path, swap: str):
    client, store = _client(tmp_path)
    a = _seal(client, "caller_key_sealbind0a")
    b = _seal(client, "caller_key_sealbind0b")
    a_dir = tmp_path / "executions" / a.receipt["execution_id"]
    b_dir = tmp_path / "executions" / b.receipt["execution_id"]
    if swap == "another-run":
        shutil.copyfile(b_dir / "seal.json", a_dir / "seal.json")
    else:
        stored = json.loads((a_dir / "seal.json").read_text(encoding="utf-8"))
        stored["receipt"] = {}
        (a_dir / "seal.json").write_text(json.dumps(stored), encoding="utf-8")
        _resign(store, a_dir)
    for query in ("?format=json", ""):
        page = client.get(f"/seals/{a.receipt['receipt_id']}{query}")
        assert page.status_code == 409
        assert page.json()["error"] == "seal_unavailable"
        assert "X-OpenAdapt-Issuer-Fingerprint" not in page.headers
    assert (
        client.get(f"/seals/{b.receipt['receipt_id']}?format=json").status_code == 200
    )


def _try_lock(path: Path, acquired: threading.Event, release: threading.Event):
    with keys._publish_dir_lock(path):
        acquired.set()
        release.wait(10)


def test_a_live_publish_lock_is_never_stolen_by_age(tmp_path: Path, monkeypatch):
    final = tmp_path / "ed25519.pem"
    real_time = time.time
    with keys._publish_dir_lock(final):
        monkeypatch.setattr(time, "time", lambda: real_time() + 31)
        acquired, release = threading.Event(), threading.Event()
        waiter = threading.Thread(target=_try_lock, args=(final, acquired, release))
        waiter.start()
        assert not acquired.wait(0.5)  # the live holder keeps it
    assert acquired.wait(5)  # released cleanly, then the waiter gets it
    release.set()
    waiter.join(5)
    assert not (tmp_path / "ed25519.pem.publish.lock").exists()


def test_a_dead_holders_publish_lock_is_recovered(tmp_path: Path):
    import subprocess
    import sys

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    lock = tmp_path / "ed25519.pem.publish.lock"
    lock.mkdir()
    (lock / f"owner.{child.pid}.0").touch()  # fresh mtime
    acquired, release = threading.Event(), threading.Event()
    release.set()
    waiter = threading.Thread(
        target=_try_lock, args=(tmp_path / "ed25519.pem", acquired, release)
    )
    waiter.start()
    assert acquired.wait(5)
    waiter.join(5)
    assert not lock.exists()
    assert not list(tmp_path.glob("*.stale"))


def test_a_receipt_from_another_run_is_refused_in_this_runs_directory(tmp_path):
    """B's matching receipt and seal under A's directory never answer for A."""
    client, _ = _client(tmp_path)
    a = _seal(client, "caller_key_execbind0a")
    b = _seal(client, "caller_key_execbind0b")
    a_dir = tmp_path / "executions" / a.receipt["execution_id"]
    b_dir = tmp_path / "executions" / b.receipt["execution_id"]
    for name in ("receipt.json", "seal.json"):
        shutil.copyfile(b_dir / name, a_dir / name)
    response = client.get(f"/v1/executions/{a.receipt['execution_id']}/receipt")
    assert response.status_code == 409
    assert response.json()["error"] == "seal_unavailable"
    assert "X-OpenAdapt-Issuer-Fingerprint" not in response.headers


def test_a_seal_naming_no_execution_is_refused(tmp_path: Path):
    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_noexecid01")
    directory = tmp_path / "executions" / seal.receipt["execution_id"]
    for name in ("receipt.json", "seal.json"):
        stored = json.loads((directory / name).read_text(encoding="utf-8"))
        receipt = stored["receipt"] if name == "seal.json" else stored
        del receipt["execution_id"]
        (directory / name).write_text(json.dumps(stored), encoding="utf-8")
    _resign(store, directory)
    for query in ("?format=json", ""):
        page = client.get(f"/seals/{seal.receipt['receipt_id']}{query}")
        assert page.status_code == 409
        assert page.json()["error"] == "seal_unavailable"


def test_the_seal_page_demo_flag_comes_from_the_seal_it_serves(
    tmp_path: Path, monkeypatch
):
    """seal.json vanishing after the seal is read never drops the demo flag."""
    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_demoonce01")
    assert seal.issuer_key_fingerprint == store.demo_fingerprint
    path = tmp_path / "executions" / seal.receipt["execution_id"] / "seal.json"
    saved = path.read_bytes()
    real_stored_seal = store._stored_seal

    def read_once(execution_id: str):
        found = real_stored_seal(execution_id)
        path.unlink(missing_ok=True)
        return found

    monkeypatch.setattr(store, "_stored_seal", read_once)
    for query in ("?format=json", ""):
        path.write_bytes(saved)
        page = client.get(f"/seals/{seal.receipt['receipt_id']}{query}")
        assert page.status_code == 200
        assert page.headers["X-OpenAdapt-Demo"] == "synthetic-demo-app"
        assert page.headers["X-OpenAdapt-Issuer-Fingerprint"] == (
            store.demo_fingerprint
        )
        if not query:
            assert "Demo key." in page.text


def test_a_receipt_sealed_before_seal_signature_existed_is_served(tmp_path):
    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_preseal001")
    directory = tmp_path / "executions" / seal.receipt["execution_id"]
    for name in ("receipt.json", "seal.json"):
        stored = json.loads((directory / name).read_text(encoding="utf-8"))
        receipt = stored["receipt"] if name == "seal.json" else stored
        receipt.pop("seal_signature", None)
        (directory / name).write_text(json.dumps(stored), encoding="utf-8")
    _resign(store, directory)
    response = client.get(f"/v1/executions/{seal.receipt['execution_id']}/receipt")
    assert response.status_code == 200
    assert "seal_signature" not in response.json()
    assert response.json()["execution_id"] == seal.receipt["execution_id"]
    page = client.get(f"/seals/{seal.receipt['receipt_id']}?format=json")
    assert page.status_code == 200


def _pause_when_lock_appears(monkeypatch, lock_dir: Path):
    """Pause the publishing thread the moment the staging directory it fills
    before installing ``lock_dir`` first exists."""
    appeared, resume = threading.Event(), threading.Event()
    real_mkdir = os.mkdir

    def mkdir(path, *a, **k):
        real_mkdir(path, *a, **k)
        name = Path(path).name
        staging = name.startswith(f"{lock_dir.name}.") and name.endswith(".staging")
        if staging and not appeared.is_set():
            appeared.set()
            resume.wait(10)

    monkeypatch.setattr(keys.os, "mkdir", mkdir)
    return appeared, resume


def test_a_publish_lock_without_its_owner_yet_is_kept_in_the_window(
    tmp_path: Path, monkeypatch
):
    """A holder paused while filling its lock is never evicted: the lock is
    not at its name until it holds its owner file (see
    test_execute_seal_role: a paused holder never holds alongside another)."""
    final = tmp_path / "ed25519.pem"
    lock_dir = tmp_path / "ed25519.pem.publish.lock"
    appeared, resume = _pause_when_lock_appears(monkeypatch, lock_dir)
    acquired, release = threading.Event(), threading.Event()
    holder = threading.Thread(target=_try_lock, args=(final, acquired, release))
    holder.start()
    try:
        assert appeared.wait(5)
        real_time = time.time
        monkeypatch.setattr(time, "time", lambda: real_time() + 3600)
        assert not lock_dir.exists()  # never empty at its name
        keys._break_stale_lock(lock_dir)
        assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".staging")]
    finally:
        resume.set()
    assert acquired.wait(5)
    release.set()
    holder.join(5)
    assert not lock_dir.exists()


def test_a_late_waiter_never_clears_a_fresh_holders_lock(tmp_path: Path, monkeypatch):
    """A waiter paused after judging the old owner dead resumes harmlessly."""
    import subprocess
    import sys

    final = tmp_path / "ed25519.pem"
    lock_dir = tmp_path / "ed25519.pem.publish.lock"
    code = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "from openadapt_flow.execute import keys\n"
        "held = keys._publish_dir_lock(Path(sys.argv[1]))\n"
        "held.__enter__()\n"
        "os._exit(0)\n"
    )
    child = subprocess.run([sys.executable, "-c", code, str(final)], check=True)
    assert child.returncode == 0 and lock_dir.is_dir()  # held by a dead PID
    judged, resume = threading.Event(), threading.Event()
    real_pid_alive = keys._pid_alive
    late = threading.current_thread()  # replaced by the late waiter below

    def pid_alive(pid: int) -> bool:
        alive = real_pid_alive(pid)
        if threading.current_thread() is late and not alive:
            judged.set()
            resume.wait(10)
        return alive

    monkeypatch.setattr(_key_lock, "_pid_alive", pid_alive)
    late = threading.Thread(target=keys._break_stale_lock, args=(lock_dir,))
    late.start()
    assert judged.wait(5)
    acquired, release = threading.Event(), threading.Event()
    fresh = threading.Thread(target=_try_lock, args=(final, acquired, release))
    fresh.start()
    try:
        assert acquired.wait(5)  # another waiter recovered it and holds it now
        resume.set()
        late.join(5)
        assert not late.is_alive()
        assert lock_dir.is_dir()
        assert any(entry.name.startswith("owner.") for entry in lock_dir.iterdir())
        second, done = threading.Event(), threading.Event()
        done.set()
        intruder = threading.Thread(target=_try_lock, args=(final, second, done))
        intruder.start()
        assert not second.wait(0.5)  # the fresh holder still excludes others
    finally:
        resume.set()
        release.set()
    fresh.join(5)
    assert second.wait(5)
    intruder.join(5)
    assert not lock_dir.exists()


def _resealed_as(store: Any, directory: Path, receipt_id: str) -> None:
    """Rewrite this run's receipt and seal to name ``receipt_id`` instead."""
    for name in ("receipt.json", "seal.json"):
        stored = json.loads((directory / name).read_text(encoding="utf-8"))
        receipt = stored["receipt"] if name == "seal.json" else stored
        receipt["receipt_id"] = receipt_id
        (directory / name).write_text(json.dumps(stored), encoding="utf-8")
    _resign(store, directory)


def test_the_receipt_endpoint_judges_one_status_snapshot(tmp_path, monkeypatch):
    """A later read showing no receipt id never lets another receipt through."""
    from openadapt_types.execute import ExecuteLifecycleStateV1, ExecuteStatusV1

    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_onestatus1")
    execution_id = seal.receipt["execution_id"]
    _resealed_as(store, tmp_path / "executions" / execution_id, "receipt_swapped0001")
    real_get_status = store.get_status
    reads: list[int] = []

    def terminal_then_running(eid: str):
        reads.append(1)
        if len(reads) == 1:
            return real_get_status(eid)
        return ExecuteStatusV1(
            execution_id=eid,
            state=ExecuteLifecycleStateV1.RUNNING,
            updated_at=real_get_status(eid).updated_at,
        )

    monkeypatch.setattr(store, "get_status", terminal_then_running)
    response = client.get(f"/v1/executions/{execution_id}/receipt")
    assert response.status_code == 409
    assert response.json()["error"] == "seal_unavailable"
    assert "X-OpenAdapt-Issuer-Fingerprint" not in response.headers
    assert len(reads) == 1


def test_a_seal_page_serves_only_the_receipt_the_status_names(tmp_path: Path):
    client, _ = _client(tmp_path)
    seal = _seal(client, "caller_key_statusname")
    execution_id = seal.receipt["execution_id"]
    path = tmp_path / "executions" / execution_id / "status.json"
    status = json.loads(path.read_text(encoding="utf-8"))
    status["evidence_receipt_id"] = "receipt_newer000001"
    path.write_text(json.dumps(status), encoding="utf-8")
    assert client.get(f"/v1/executions/{execution_id}/receipt").status_code == 409
    for query in ("?format=json", ""):
        page = client.get(f"/seals/{execution_id}{query}")
        assert page.status_code == 409
        assert page.json()["error"] == "seal_unavailable"
        assert "X-OpenAdapt-Issuer-Fingerprint" not in page.headers


def test_another_runs_seal_index_never_labels_this_seal_demo(tmp_path: Path):
    def runner(admission, request, run_dir):
        return _verified(request, demo_app=False)

    client, store = _client(
        tmp_path,
        seed_admissions=(*mockmed_admissions(), _real_admission()),
        runner=runner,
    )
    demo = _seal(client, "caller_key_indexdemo1")
    real = _seal(client, "caller_key_indexreal1", environment_id=REAL_ENVIRONMENT)
    assert real.issuer_key_fingerprint == store.fingerprint
    a = tmp_path / "executions" / real.receipt["execution_id"]
    b = tmp_path / "executions" / demo.receipt["execution_id"]
    index = json.loads((b / "seal-index.json").read_text(encoding="utf-8"))
    assert index["issuer_key_fingerprint"] == store.demo_fingerprint
    shutil.copyfile(b / "seal-index.json", a / "seal-index.json")
    # Codex R31: an index that does not describe this seal leaves its role
    # unrecorded, so the seal is refused rather than labelled either way.
    for query in ("?format=json", ""):
        page = client.get(f"/seals/{real.receipt['receipt_id']}{query}")
        assert page.status_code == 409
        assert "X-OpenAdapt-Demo" not in page.headers
    receipt = client.get(f"/v1/executions/{real.receipt['execution_id']}/receipt")
    assert receipt.status_code == 409
    assert "X-OpenAdapt-Demo" not in receipt.headers


def test_mcp_serves_a_legacy_receipt_as_stored(tmp_path: Path):
    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_mcplegacy1")
    execution_id = seal.receipt["execution_id"]
    directory = tmp_path / "executions" / execution_id
    for name in ("receipt.json", "seal.json"):
        stored = json.loads((directory / name).read_text(encoding="utf-8"))
        receipt = stored["receipt"] if name == "seal.json" else stored
        receipt.pop("seal_signature", None)
        (directory / name).write_text(json.dumps(stored), encoding="utf-8")
    _resign(store, directory)
    rpc = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "get_execution_receipt",
                "arguments": {"execution_id": execution_id},
            },
        },
    ).json()
    served = json.loads(rpc["result"]["content"][0]["text"])
    stored = json.loads((directory / "receipt.json").read_text(encoding="utf-8"))
    assert served == stored
    assert "seal_signature" not in served


@pytest.mark.parametrize("pid_text", ["dead", "unreadable"])
def test_a_legacy_pid_publish_lock_is_recovered(tmp_path: Path, pid_text: str):
    """A lock an older version left holding ``pid`` never blocks forever."""
    import subprocess
    import sys

    lock = tmp_path / "ed25519.pem.publish.lock"
    lock.mkdir()
    if pid_text == "dead":
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        (lock / "pid").write_text(str(child.pid), encoding="ascii")
    else:
        (lock / "pid").write_text("not a pid", encoding="ascii")
        stale = time.time() - 3600
        os.utime(lock, (stale, stale))
    acquired, release = threading.Event(), threading.Event()
    release.set()
    waiter = threading.Thread(
        target=_try_lock, args=(tmp_path / "ed25519.pem", acquired, release)
    )
    waiter.daemon = True
    waiter.start()
    assert acquired.wait(5)
    waiter.join(5)
    assert not lock.exists()


def test_a_legacy_pid_lock_held_by_a_live_process_is_kept(tmp_path: Path):
    lock = tmp_path / "ed25519.pem.publish.lock"
    lock.mkdir()
    (lock / "pid").write_text(str(os.getpid()), encoding="ascii")
    stale = time.time() - 3600
    os.utime(lock, (stale, stale))
    keys._break_stale_lock(lock)
    assert (lock / "pid").is_file()


def test_a_permanent_mkdir_failure_is_raised_not_retried(tmp_path, monkeypatch):
    lock = tmp_path / "ed25519.pem.publish.lock"

    def denied(path, *args, **kwargs):
        raise PermissionError(errno.EACCES, "denied", str(path))

    monkeypatch.setattr(keys.os, "mkdir", denied)
    with pytest.raises(PermissionError):
        keys._acquire_owned_dir(lock)
    assert not lock.exists()
    assert not list(tmp_path.glob("*.tmp.*"))


def _mcp_receipt(client, execution_id: str) -> dict[str, Any]:
    return client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "get_execution_receipt",
                "arguments": {"execution_id": execution_id},
            },
        },
    ).json()


def test_mcp_refuses_another_runs_receipt_like_http(tmp_path: Path):
    """B's receipt.json over A's: MCP refuses it, exactly like /receipt."""
    client, _ = _client(tmp_path)
    a = _seal(client, "caller_key_mcpbinda1")
    b = _seal(client, "caller_key_mcpbindb1")
    a_dir = tmp_path / "executions" / a.receipt["execution_id"]
    b_dir = tmp_path / "executions" / b.receipt["execution_id"]
    shutil.copyfile(b_dir / "receipt.json", a_dir / "receipt.json")
    http = client.get(f"/v1/executions/{a.receipt['execution_id']}/receipt")
    assert http.status_code == 409
    result = _mcp_receipt(client, a.receipt["execution_id"])["result"]
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"])["error"] == "seal_unavailable"
    assert b.receipt["execution_id"] not in json.dumps(result)


def test_a_seal_page_without_status_is_refused(tmp_path: Path):
    client, _ = _client(tmp_path)
    seal = _seal(client, "caller_key_nostatus1")
    (tmp_path / "executions" / seal.receipt["execution_id"] / "status.json").unlink()
    for query in ("?format=json", ""):
        page = client.get(f"/seals/{seal.receipt['execution_id']}{query}")
        assert page.status_code == 409
        assert page.json()["error"] == "seal_unavailable"


def test_a_seal_page_over_a_schema_invalid_receipt_is_refused(tmp_path: Path):
    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_nocontract")
    directory = tmp_path / "executions" / seal.receipt["execution_id"]
    for name in ("receipt.json", "seal.json"):
        stored = json.loads((directory / name).read_text(encoding="utf-8"))
        receipt = stored["receipt"] if name == "seal.json" else stored
        del receipt["contracts"]
        (directory / name).write_text(json.dumps(stored), encoding="utf-8")
    _resign(store, directory)
    for query in ("?format=json", ""):
        page = client.get(f"/seals/{seal.receipt['receipt_id']}{query}")
        assert page.status_code == 409
        assert page.json()["error"] == "seal_unavailable"


def test_a_legacy_lock_holding_only_pid_tmp_is_recovered(tmp_path: Path):
    """An older publisher that died before renaming pid.tmp never blocks."""
    import subprocess
    import sys

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    lock = tmp_path / "ed25519.pem.publish.lock"
    lock.mkdir()
    (lock / "pid.tmp").write_text(str(child.pid), encoding="ascii")
    stale = time.time() - 3600
    os.utime(lock, (stale, stale))
    keys._break_stale_lock(lock)
    assert not lock.exists()


def test_a_fresh_legacy_pid_tmp_lock_is_kept(tmp_path: Path):
    lock = tmp_path / "ed25519.pem.publish.lock"
    lock.mkdir()
    (lock / "pid.tmp").write_text("123", encoding="ascii")
    keys._break_stale_lock(lock)
    assert (lock / "pid.tmp").is_file()


def test_a_regular_file_at_the_lock_path_is_raised_not_retried(tmp_path: Path):
    lock = tmp_path / "ed25519.pem.publish.lock"
    lock.touch()
    with pytest.raises(OSError):
        keys._acquire_owned_dir(lock)
    assert lock.is_file()
    assert not list(tmp_path.glob("*.tmp.*"))


# Codex R30: one sealed-receipt contract for Python, HTTP, MCP and /seals.


def _refused_everywhere(client: Any, store: Any, execution_id: str, seal_id: str):
    from openadapt_flow.execute.service import ExecuteServiceError

    http = client.get(f"/v1/executions/{execution_id}/receipt")
    assert http.status_code == 409, http.text
    assert http.json()["error"] == "seal_unavailable"
    assert "X-OpenAdapt-Issuer-Fingerprint" not in http.headers
    result = _mcp_receipt(client, execution_id)["result"]
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"])["error"] == "seal_unavailable"
    for query in ("?format=json", ""):
        page = client.get(f"/seals/{seal_id}{query}")
        assert page.status_code == 409, page.text
        assert page.json()["error"] == "seal_unavailable"
    with pytest.raises(ExecuteServiceError) as refused:
        store.get_receipt(execution_id)
    assert refused.value.status_code == 409


def test_a_seal_with_a_corrupt_signature_is_refused_everywhere(tmp_path: Path):
    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_badsig0001")
    execution_id = seal.receipt["execution_id"]
    path = tmp_path / "executions" / execution_id / "seal.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    raw = bytearray(bytes.fromhex(stored["signature"].split(":", 1)[1]))
    raw[0] ^= 0x01
    stored["signature"] = "ed25519:" + raw.hex()
    path.write_text(json.dumps(stored), encoding="utf-8")
    _refused_everywhere(client, store, execution_id, seal.receipt["receipt_id"])


def test_a_seal_signed_by_an_unknown_key_is_refused(tmp_path: Path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from openadapt_flow.execute.service import _canonical_json

    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_foreign001")
    execution_id = seal.receipt["execution_id"]
    path = tmp_path / "executions" / execution_id / "seal.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    foreign = Ed25519PrivateKey.generate()
    stored["issuer_key_fingerprint"] = fingerprint_of(foreign.public_key())
    stored["signature"] = keys.sign_bytes(foreign, _canonical_json(stored["receipt"]))
    path.write_text(json.dumps(stored), encoding="utf-8")
    _refused_everywhere(client, store, execution_id, seal.receipt["receipt_id"])


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("terminal_outcome", "reconciliation_required"),
        ("execution_id", "execution_someoneelse01"),
    ],
)
def test_a_contradictory_terminal_status_refuses_the_receipt(
    tmp_path: Path, field: str, value: str
):
    client, store = _client(tmp_path)
    seal = _seal(client, f"caller_key_status_{field[:6]}")
    assert seal.receipt["outcome"] == "verified"
    execution_id = seal.receipt["execution_id"]
    path = tmp_path / "executions" / execution_id / "status.json"
    status = json.loads(path.read_text(encoding="utf-8"))
    status[field] = value
    path.write_text(json.dumps(status), encoding="utf-8")
    _refused_everywhere(client, store, execution_id, seal.receipt["receipt_id"])


def test_a_schema_invalid_stored_receipt_is_409_on_http_and_mcp(tmp_path: Path):
    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_nocontrhttp")
    execution_id = seal.receipt["execution_id"]
    path = tmp_path / "executions" / execution_id / "receipt.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    del stored["contracts"]
    path.write_text(json.dumps(stored), encoding="utf-8")
    _refused_everywhere(client, store, execution_id, seal.receipt["receipt_id"])


def test_python_get_receipt_refuses_a_receipt_without_its_seal(tmp_path: Path):
    from openadapt_flow.execute.service import ExecuteServiceError

    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_pynoseal01")
    execution_id = seal.receipt["execution_id"]
    assert store.get_receipt(execution_id).outcome.value == "verified"
    (tmp_path / "executions" / execution_id / "seal.json").unlink()
    with pytest.raises(ExecuteServiceError) as refused:
        store.get_receipt(execution_id)
    assert refused.value.status_code == 409
    assert refused.value.error == "seal_unavailable"


def test_a_lock_released_just_after_the_waiter_looks_is_retried(tmp_path, monkeypatch):
    """The holder releasing right after the waiter's first look at the lock
    is contention, never ENOTEMPTY raised out of the waiter."""
    lock = tmp_path / "ed25519.pem.publish.lock"
    lock.mkdir()
    (lock / "owner.1.held").touch()
    real_stat, real_lstat = os.stat, os.lstat

    looked: list[bool] = []

    def release_after(real):
        def look(path, *args, **kwargs):
            found = real(path, *args, **kwargs)
            if not looked and os.fspath(path) == str(lock):
                looked.append(True)  # the holder releases just after the look
                os.unlink(os.path.join(str(lock), "owner.1.held"))
                os.rmdir(lock)
            return found

        return look

    monkeypatch.setattr(os, "stat", release_after(real_stat))
    monkeypatch.setattr(os, "lstat", release_after(real_lstat))
    assert keys._acquire_owned_dir(lock) is None
    monkeypatch.setattr(os, "stat", real_stat)
    monkeypatch.setattr(os, "lstat", real_lstat)
    assert not lock.exists()
    assert not list(tmp_path.glob("*.tmp.*"))
    token = keys._acquire_owned_dir(lock)
    assert token is not None and (lock / token).is_file()


def test_a_symlink_to_a_directory_at_the_lock_path_is_raised(tmp_path: Path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    lock = tmp_path / "ed25519.pem.publish.lock"
    lock.symlink_to(target, target_is_directory=True)
    with pytest.raises(OSError):
        keys._acquire_owned_dir(lock)
    assert lock.is_symlink()
    assert not list(tmp_path.glob("*.tmp.*"))


def test_a_legacy_pid_tmp_lock_of_a_live_process_is_kept(tmp_path: Path):
    lock = tmp_path / "ed25519.pem.publish.lock"
    lock.mkdir()
    (lock / "pid.tmp").write_text(str(os.getpid()), encoding="ascii")
    stale = time.time() - 60
    os.utime(lock, (stale, stale))
    keys._break_stale_lock(lock)
    assert (lock / "pid.tmp").is_file()


def test_a_rotated_demo_keys_seal_is_still_signature_checked(tmp_path: Path):
    """After the demo key changes, the old seal verifies only under the key
    the worker recorded for it: a flipped bit is still refused."""
    from openadapt_flow.execute.keys import DEMO_KEY_DIR, key_dir
    from openadapt_flow.execute.service import ExecuteService, ExecuteServiceError

    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_rotsig0001")
    execution_id = seal.receipt["execution_id"]
    shutil.rmtree(key_dir(tmp_path / DEMO_KEY_DIR))
    fresh = ExecuteService(tmp_path, token="test-token")
    assert fresh.demo_fingerprint != seal.issuer_key_fingerprint
    assert fresh.get_receipt(execution_id).receipt_id == seal.receipt["receipt_id"]
    path = tmp_path / "executions" / execution_id / "seal.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    raw = bytearray(bytes.fromhex(stored["signature"].split(":", 1)[1]))
    raw[-1] ^= 0x80
    stored["signature"] = "ed25519:" + raw.hex()
    path.write_text(json.dumps(stored), encoding="utf-8")
    with pytest.raises(ExecuteServiceError) as refused:
        fresh.get_receipt(execution_id)
    assert refused.value.error == "seal_unavailable"


def test_an_issuer_file_holding_another_key_is_no_issuer(tmp_path: Path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from openadapt_flow.execute.keys import DEMO_KEY_DIR, key_dir
    from openadapt_flow.execute.service import ExecuteService, ExecuteServiceError

    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_issuerfile")
    shutil.rmtree(key_dir(tmp_path / DEMO_KEY_DIR))
    fresh = ExecuteService(tmp_path, token="test-token")
    name = seal.issuer_key_fingerprint.split(":", 1)[1] + ".json"
    other = Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex()
    (tmp_path / "issuers" / name).write_text(
        json.dumps({"public_key_hex": other, "demo": True}), encoding="ascii"
    )
    with pytest.raises(ExecuteServiceError) as refused:
        fresh.get_receipt(seal.receipt["execution_id"])
    assert refused.value.error == "seal_unavailable"
