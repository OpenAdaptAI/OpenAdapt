"""Codex R31: every seal is served under the role its issuer was recorded
with, ambiguous or unreadable records are refused with 409, the publish lock
is taken by an atomic mkdir, and a reward envelope answers only for its own
receipt id."""

from __future__ import annotations

import errno
import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from openadapt_flow.execute import keys  # noqa: E402
from openadapt_flow.execute.keys import DEMO_KEY_DIR, key_dir  # noqa: E402
from openadapt_flow.mockmed.execute_seed import mockmed_admissions  # noqa: E402

from .test_execute_demo_key import (  # noqa: E402
    REAL_ENVIRONMENT,
    _real_admission,
    _seal,
    _verified,
)
from .test_execute_ref import _client  # noqa: E402
from .test_execute_seal_integrity import (  # noqa: E402
    _refused_everywhere,
    _resign,
    _try_lock,
)


def _real_client(tmp_path: Path) -> tuple[Any, Any]:
    def runner(admission, request, run_dir):
        return _verified(request, demo_app=False)

    return _client(
        tmp_path,
        seed_admissions=(*mockmed_admissions(), _real_admission()),
        runner=runner,
    )


def _main_index(directory: Path) -> None:
    """Rewrite seal-index.json in origin/main's shape: no demo, no issuer."""
    path = directory / "seal-index.json"
    index = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(
        json.dumps(
            {"receipt_id": index["receipt_id"], "execution_id": index["execution_id"]}
        ),
        encoding="utf-8",
    )


# 1. P1: a seal sealed before the demo-key split is never served as verified.


@pytest.mark.parametrize("app", ["synthetic", "real"])
def test_a_pre_upgrade_seal_is_refused_after_the_upgrade(tmp_path: Path, app: str):
    """main signed every run, synthetic or not, with the worker key and wrote
    no demo flag: such a seal is ambiguous, so it is refused, never served as
    a fresh ordinary verified receipt."""
    client, store = _real_client(tmp_path)
    if app == "real":
        seal = _seal(client, "caller_key_preupreal1", environment_id=REAL_ENVIRONMENT)
    else:
        seal = _seal(client, "caller_key_preupsynth")
    directory = tmp_path / "executions" / seal.receipt["execution_id"]
    path = directory / "seal.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["issuer_key_fingerprint"] = store.fingerprint  # main's one key
    path.write_text(json.dumps(stored), encoding="utf-8")
    _resign(store, directory)
    _main_index(directory)
    upgraded, fresh = _real_client(tmp_path)
    _refused_everywhere(
        upgraded, fresh, seal.receipt["execution_id"], seal.receipt["receipt_id"]
    )


def test_an_ordinary_seal_without_its_index_is_refused(tmp_path: Path):
    client, store = _real_client(tmp_path)
    seal = _seal(client, "caller_key_noindex001", environment_id=REAL_ENVIRONMENT)
    directory = tmp_path / "executions" / seal.receipt["execution_id"]
    (directory / "seal-index.json").unlink()
    _refused_everywhere(
        client, store, seal.receipt["execution_id"], seal.receipt["receipt_id"]
    )


def test_every_new_seal_records_its_demo_flag_and_issuer_role(tmp_path: Path):
    client, store = _real_client(tmp_path)
    demo = _seal(client, "caller_key_rolerec001")
    real = _seal(client, "caller_key_rolerec002", environment_id=REAL_ENVIRONMENT)
    for seal, expected in ((demo, True), (real, False)):
        directory = tmp_path / "executions" / seal.receipt["execution_id"]
        index = json.loads((directory / "seal-index.json").read_text("utf-8"))
        assert index["demo"] is expected
        assert index["issuer_key_fingerprint"] == seal.issuer_key_fingerprint
        name = seal.issuer_key_fingerprint.split(":", 1)[1] + ".json"
        record = json.loads((tmp_path / "issuers" / name).read_text("utf-8"))
        assert record["demo"] is expected


# 2. P2: the issuer archive remembers a rotated demo key as a demo key.


def _rotated_demo_seal(tmp_path: Path) -> tuple[Any, Any, Any]:
    client, _ = _client(tmp_path)
    seal = _seal(client, "caller_key_rotrole001")
    shutil.rmtree(key_dir(tmp_path / DEMO_KEY_DIR))
    fresh_client, fresh = _client(tmp_path)
    assert fresh.demo_fingerprint != seal.issuer_key_fingerprint
    return fresh_client, fresh, seal


def test_a_rotated_demo_seal_keeps_its_label_without_its_index(tmp_path: Path):
    client, _, seal = _rotated_demo_seal(tmp_path)
    directory = tmp_path / "executions" / seal.receipt["execution_id"]
    (directory / "seal-index.json").rename(directory / "seal-index.json.aside")
    for query in ("?format=json", ""):
        page = client.get(f"/seals/{seal.receipt['receipt_id']}{query}")
        assert page.status_code == 200, page.text
        assert page.headers["X-OpenAdapt-Demo"] == "synthetic-demo-app"
        if not query:
            assert "Demo key." in page.text
    receipt = client.get(f"/v1/executions/{seal.receipt['execution_id']}/receipt")
    assert receipt.status_code == 200
    assert receipt.headers["X-OpenAdapt-Demo"] == "synthetic-demo-app"


def test_an_index_contradicting_the_issuer_role_is_refused(tmp_path: Path):
    client, store, seal = _rotated_demo_seal(tmp_path)
    directory = tmp_path / "executions" / seal.receipt["execution_id"]
    path = directory / "seal-index.json"
    index = json.loads(path.read_text(encoding="utf-8"))
    index["demo"] = False
    path.write_text(json.dumps(index), encoding="utf-8")
    _refused_everywhere(
        client, store, seal.receipt["execution_id"], seal.receipt["receipt_id"]
    )


def test_an_archived_issuer_without_a_role_is_refused(tmp_path: Path):
    """A ``.pub`` from before roles were recorded names no role: ambiguous."""
    client, store, seal = _rotated_demo_seal(tmp_path)
    stem = seal.issuer_key_fingerprint.split(":", 1)[1]
    record = json.loads((tmp_path / "issuers" / f"{stem}.json").read_text("utf-8"))
    (tmp_path / "issuers" / f"{stem}.json").unlink()
    (tmp_path / "issuers" / f"{stem}.pub").write_text(
        record["public_key_hex"] + "\n", encoding="ascii"
    )
    _refused_everywhere(
        client, store, seal.receipt["execution_id"], seal.receipt["receipt_id"]
    )


# 3. P2: an unreadable status, receipt or seal is 409, never a 500.


def test_a_terminal_status_without_its_outcome_is_refused(tmp_path: Path):
    client, store = _client(tmp_path)
    seal = _seal(client, "caller_key_nooutcome1")
    execution_id = seal.receipt["execution_id"]
    path = tmp_path / "executions" / execution_id / "status.json"
    status = json.loads(path.read_text(encoding="utf-8"))
    del status["terminal_outcome"]
    path.write_text(json.dumps(status), encoding="utf-8")
    # The status no longer names the receipt, so /seals finds it only by the
    # execution's own id.
    _refused_everywhere(client, store, execution_id, execution_id)
    assert client.get(f"/seals/{seal.receipt['receipt_id']}").status_code == 404


@pytest.mark.parametrize("name", ["receipt.json", "seal.json", "status.json"])
def test_too_deeply_nested_json_is_refused(tmp_path: Path, name: str):
    client, store = _client(tmp_path)
    seal = _seal(client, f"caller_key_deep_{name[:4]}")
    execution_id = seal.receipt["execution_id"]
    path = tmp_path / "executions" / execution_id / name
    path.write_text("[" * 200_000 + "]" * 200_000, encoding="utf-8")
    seal_id = execution_id if name == "status.json" else seal.receipt["receipt_id"]
    _refused_everywhere(client, store, execution_id, seal_id)
    if name == "status.json":
        assert client.get(f"/seals/{seal.receipt['receipt_id']}").status_code == 404


# 4 and 5. P2: the publish lock is taken by an atomic mkdir.


def test_a_legacy_publishers_empty_lock_is_never_replaced(tmp_path: Path):
    """An older publisher that just made the directory, before writing its
    pid, holds the lock: a newer publisher never replaces it."""
    lock = tmp_path / "ed25519.pem.publish.lock"
    os.mkdir(lock)
    assert keys._acquire_owned_dir(lock) is None
    keys._break_stale_lock(lock)  # fresh: within the stale window
    assert lock.is_dir() and not os.listdir(lock)


def test_consecutive_windows_handoffs_never_raise(tmp_path: Path, monkeypatch):
    """Where renaming onto a directory is denied (Windows), holders that
    release just after each look are contention, never PermissionError."""
    lock = tmp_path / "ed25519.pem.publish.lock"
    real_lstat = os.lstat

    def denied(src, dst):
        raise PermissionError(errno.EACCES, "Access is denied", str(dst))

    def hold() -> None:
        os.mkdir(lock)
        (lock / "owner.1.held").touch()

    def release_after(path, *args, **kwargs):
        found = real_lstat(path, *args, **kwargs)
        if os.fspath(path) == str(lock) and (lock / "owner.1.held").exists():
            os.unlink(lock / "owner.1.held")
            os.rmdir(lock)
        return found

    monkeypatch.setattr(keys.os, "rename", denied, raising=False)
    monkeypatch.setattr(os, "lstat", release_after)
    for _ in range(2):
        hold()
        assert keys._acquire_owned_dir(lock) is None
        assert not lock.exists()
    monkeypatch.setattr(os, "lstat", real_lstat)
    token = keys._acquire_owned_dir(lock)
    assert token is not None and (lock / token).is_file()
    assert not list(tmp_path.glob("*.tmp.*"))


def test_a_holder_evicted_before_writing_its_owner_never_holds(
    tmp_path: Path, monkeypatch
):
    """A holder paused while filling its staging directory, past the stale
    window, never holds the lock alongside the next holder: its lock is not
    at the name yet, and installing it there never replaces another."""
    lock = tmp_path / "ed25519.pem.publish.lock"
    appeared, resume = threading.Event(), threading.Event()
    real_mkdir = os.mkdir
    paused = threading.current_thread()  # replaced by the holder below

    def mkdir(path, *args, **kwargs):
        real_mkdir(path, *args, **kwargs)
        name = os.path.basename(os.fspath(path))
        if threading.current_thread() is paused and name.endswith(".staging"):
            appeared.set()
            resume.wait(10)

    monkeypatch.setattr(keys.os, "mkdir", mkdir)
    outcome: list[str | None] = []
    paused = threading.Thread(
        target=lambda: outcome.append(keys._acquire_owned_dir(lock))
    )
    paused.start()
    try:
        assert appeared.wait(5)
        real_time = time.time
        monkeypatch.setattr(keys.time, "time", lambda: real_time() + 3600)
        keys._break_stale_lock(lock)  # nothing at the name to evict
        assert not lock.exists()
        token = keys._acquire_owned_dir(lock)
        assert token is not None
    finally:
        resume.set()
    paused.join(5)
    assert outcome == [None]
    assert sorted(os.listdir(lock)) == sorted([token, "pid", "pid.tmp"])
    keys._release_owned_dir(lock, token)
    assert not lock.exists()


def test_racing_publishers_hold_the_lock_one_at_a_time(tmp_path: Path):
    final = tmp_path / "ed25519.pem"
    inside, most, errors = [0], [0], []
    guard = threading.Lock()

    def work() -> None:
        try:
            for _ in range(5):
                with keys._publish_dir_lock(final):
                    with guard:
                        inside[0] += 1
                        most[0] = max(most[0], inside[0])
                    time.sleep(0.001)
                    with guard:
                        inside[0] -= 1
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert errors == []
    assert most[0] == 1
    assert not (tmp_path / "ed25519.pem.publish.lock").exists()


def test_a_held_lock_still_excludes_after_a_live_holder(tmp_path: Path):
    final = tmp_path / "ed25519.pem"
    acquired, release = threading.Event(), threading.Event()
    with keys._publish_dir_lock(final):
        waiter = threading.Thread(target=_try_lock, args=(final, acquired, release))
        waiter.start()
        assert not acquired.wait(0.3)
    assert acquired.wait(5)
    release.set()
    waiter.join(5)


# 6. P2: unreadable bytes in a stale legacy pid.tmp never block recovery.


def test_a_stale_legacy_pid_tmp_with_non_ascii_bytes_is_recovered(tmp_path: Path):
    lock = tmp_path / "ed25519.pem.publish.lock"
    lock.mkdir()
    (lock / "pid.tmp").write_bytes(b"\xff\xfe12")
    stale = time.time() - 3600
    os.utime(lock, (stale, stale))
    keys._break_stale_lock(lock)
    assert not lock.exists()


# 7. P2: a reward envelope answers only for its own receipt id.


def test_a_reward_envelope_under_another_receipt_id_is_refused(tmp_path: Path):
    from fastapi.testclient import TestClient

    from openadapt_flow.execute.keys import fingerprint_of, load_or_create_private_key
    from openadapt_flow.mockmed.reward_seed import (
        MOCKMED_HONEST_PATIENT,
        mockmed_episode,
        seed_mockmed,
        write_mockmed_encounter,
    )
    from openadapt_flow.reward.serve import create_app
    from openadapt_flow.reward.worker import RewardWorker, RewardWorkerError

    data = tmp_path / "reward"
    key = load_or_create_private_key(data)
    seeded = seed_mockmed(data, key, "self_signed:" + fingerprint_of(key.public_key()))
    worker = RewardWorker(seeded["tier2"], data, token="test-token")
    client = TestClient(create_app(worker))
    client.headers["Authorization"] = "Bearer test-token"
    worker.begin_episode("episode_moved_01", {"patient_id": MOCKMED_HONEST_PATIENT})
    write_mockmed_encounter(data / "mockmed" / "records.db", MOCKMED_HONEST_PATIENT)
    envelope = worker.score_episode(
        mockmed_episode(
            MOCKMED_HONEST_PATIENT,
            episode_id="episode_moved_01",
            contract_digest=worker.contract.digest,
        )
    )
    receipt_id = envelope["receipt"]["receipt_id"]
    other = "reward_receipt_" + "0" * 32
    shutil.copytree(data / "rewards" / receipt_id, data / "rewards" / other)
    assert client.get(f"/v1/rewards/{receipt_id}").status_code == 200
    moved = client.get(f"/v1/rewards/{other}")
    assert moved.status_code == 409, moved.text
    assert "X-OpenAdapt-Issuer-Fingerprint" not in moved.headers
    assert receipt_id not in moved.text
    with pytest.raises(RewardWorkerError) as refused:
        worker.get_receipt(other)
    assert refused.value.status_code == 409


def test_a_reward_envelope_with_a_broken_signature_is_refused(tmp_path: Path):
    from openadapt_flow.execute.keys import fingerprint_of, load_or_create_private_key
    from openadapt_flow.mockmed.reward_seed import (
        MOCKMED_HONEST_PATIENT,
        mockmed_episode,
        seed_mockmed,
        write_mockmed_encounter,
    )
    from openadapt_flow.reward.worker import RewardWorker, RewardWorkerError

    data = tmp_path / "reward"
    key = load_or_create_private_key(data)
    seeded = seed_mockmed(data, key, "self_signed:" + fingerprint_of(key.public_key()))
    worker = RewardWorker(seeded["tier2"], data, token="test-token")
    worker.begin_episode("episode_forged_01", {"patient_id": MOCKMED_HONEST_PATIENT})
    write_mockmed_encounter(data / "mockmed" / "records.db", MOCKMED_HONEST_PATIENT)
    envelope = worker.score_episode(
        mockmed_episode(
            MOCKMED_HONEST_PATIENT,
            episode_id="episode_forged_01",
            contract_digest=worker.contract.digest,
        )
    )
    receipt_id = envelope["receipt"]["receipt_id"]
    path = data / "rewards" / receipt_id / "envelope.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["receipt"]["scalar_reward"] = 999.0
    path.write_text(json.dumps(stored), encoding="utf-8")
    with pytest.raises(RewardWorkerError) as refused:
        worker.get_receipt(receipt_id)
    assert refused.value.status_code == 409
