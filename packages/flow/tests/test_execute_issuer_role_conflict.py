"""Codex R33: an archived issuer never changes role, a privileged cleanup of
the publish lock can never let one key replace another, a stored reward's
``unscored`` flag must match its verified receipt, a non-object stored
receipt is 409, and a status names only its own execution."""

from __future__ import annotations

import errno
import json
import os
import shutil
import threading
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from openadapt_flow.execute import keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    DEMO_KEY_DIR,
    archived_issuer,
    fingerprint_of,
    load_or_create_private_key,
    remember_issuer,
)

from .test_execute_demo_key import REAL_ENVIRONMENT, _seal  # noqa: E402
from .test_execute_ref import _client  # noqa: E402
from .test_execute_role_binding import _mcp, _reward_worker, _scored  # noqa: E402

# 1. P1: one key fingerprint keeps one role in the issuer archive.


def test_an_archived_issuer_never_changes_role(tmp_path: Path):
    key = keys.Ed25519PrivateKey.generate()
    remember_issuer(tmp_path, key, demo=True)
    remember_issuer(tmp_path, key, demo=True)  # the same role again is fine
    with pytest.raises(ValueError):
        remember_issuer(tmp_path, key, demo=False)
    archived = archived_issuer(tmp_path, fingerprint_of(key.public_key()))
    assert archived is not None and archived[1] is True


def test_an_ordinary_reward_worker_refuses_the_demo_key_dir(tmp_path: Path):
    """A synthetic worker ran here first; an ordinary worker pointed at its
    demo key directory is refused and the archive keeps the demo role."""
    from openadapt_flow.mockmed.reward_seed import _SEED_BUNDLE_IDS, MOCKMED_QUERY
    from openadapt_flow.reward.bundle import write_bundle
    from openadapt_flow.reward.worker import RewardWorker

    data = tmp_path / "reward"
    demo_worker, _ = _reward_worker(data)
    assert demo_worker.synthetic_app
    key = load_or_create_private_key(data)
    contract = tmp_path / "real-contract"
    write_bundle(
        contract,
        contract_id="reward_contract_real_app",
        oracle={
            "kind": "sqlite",
            "path": str(data / "mockmed" / "records.db"),
            "query": MOCKMED_QUERY,
        },
        channel="db",
        key=key,
        issuer_key_id="self_signed:" + fingerprint_of(key.public_key()),
        certify=False,
        **{**_SEED_BUNDLE_IDS, "environment_id": REAL_ENVIRONMENT},
    )
    with pytest.raises(ValueError):
        RewardWorker(contract, data, key_dir=data / DEMO_KEY_DIR)
    archived = archived_issuer(data, demo_worker.fingerprint)
    assert archived is not None and archived[1] is True
    assert RewardWorker(contract, data).synthetic_app is False


# 2. P2: a privileged cleanup of the lock never lets a key be replaced.


def test_a_removed_publish_lock_never_lets_a_key_be_replaced(
    tmp_path: Path, monkeypatch
):
    """Without hard links, publisher A checks the key is absent under the
    lock; a privileged older publisher's cleanup then deletes the lock (its
    read-only modes stop nobody privileged) and B publishes meanwhile. A
    must lose, never replace B's key."""
    final = tmp_path / "ed25519.pem"
    lock = tmp_path / "ed25519.pem.publish.lock"

    def no_link(src, dst, *a, **k):
        raise OSError(errno.ENOTSUP, "hard links unsupported")

    monkeypatch.setattr(keys.os, "link", no_link)
    real_exists = Path.exists
    raced: list[bool] = []

    def exists(self: Path, *a, **k) -> bool:
        found = real_exists(self, *a, **k)
        if self == final and not raced:
            raced.append(True)
            for path in (lock, *lock.rglob("*")):
                os.chmod(path, 0o700)  # what privilege ignores
            shutil.rmtree(lock)
            winner = threading.Thread(  # its own thread, so its own temp
                target=lambda: raced.append(
                    keys._publish_exclusive(final, b"winner", mode=0o600)
                )
            )
            winner.start()
            winner.join()
        return found

    monkeypatch.setattr(Path, "exists", exists)
    assert not keys._publish_exclusive(final, b"loser", mode=0o600)
    assert raced == [True, True]
    assert final.read_bytes() == b"winner"
    assert not list(tmp_path.glob("*.tmp"))


def test_the_non_replacing_rename_never_replaces(tmp_path: Path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_bytes(b"new")
    dst.write_bytes(b"old")
    with pytest.raises(FileExistsError):
        keys._rename_noreplace(src, dst)
    assert dst.read_bytes() == b"old" and src.read_bytes() == b"new"
    dst.unlink()
    keys._rename_noreplace(src, dst)
    assert dst.read_bytes() == b"new" and not src.exists()


# 3 and 4. P2: a stored reward's flag matches its receipt; a non-object
# receipt is refused with 409.


def test_an_unscored_flag_contradicting_the_receipt_is_refused(tmp_path: Path):
    from openadapt_flow.mockmed.reward_seed import (
        MOCKMED_HONEST_PATIENT,
        mockmed_episode,
    )
    from openadapt_flow.reward.worker import RewardWorkerError

    data = tmp_path / "reward"
    worker, client = _reward_worker(data)
    episode_id = "episode_unscored_01"
    worker.begin_episode(episode_id, {"patient_id": MOCKMED_HONEST_PATIENT})
    envelope = worker.score_episode(
        mockmed_episode(
            MOCKMED_HONEST_PATIENT,
            episode_id=episode_id,
            contract_digest=worker.contract.digest,
            runtime_signal="failed_platform",
        )
    )
    assert envelope["unscored"] is True
    assert envelope["receipt"]["scalar_reward"] is None
    receipt_id = envelope["receipt"]["receipt_id"]
    assert worker.get_receipt(receipt_id)["unscored"] is True
    path = data / "rewards" / receipt_id / "envelope.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["unscored"] = False  # outside both signatures
    path.write_text(json.dumps(stored), encoding="utf-8")
    response = client.get(f"/v1/rewards/{receipt_id}")
    assert response.status_code == 409, response.text
    assert response.json()["error"] == "receipt_unavailable"
    with pytest.raises(RewardWorkerError) as refused:
        worker.get_receipt(receipt_id)
    assert refused.value.status_code == 409


@pytest.mark.parametrize("receipt", [7, "text", [1, 2], True])
def test_a_non_object_stored_receipt_is_409(tmp_path: Path, receipt: object):
    from openadapt_flow.reward.worker import RewardWorkerError

    data = tmp_path / "reward"
    worker, client = _reward_worker(data)
    receipt_id = _scored(worker, data, "episode_nonobject_01")
    path = data / "rewards" / receipt_id / "envelope.json"
    path.write_text(json.dumps({"receipt": receipt}), encoding="utf-8")
    with pytest.raises(RewardWorkerError) as refused:
        worker.get_receipt_with_role(receipt_id)
    assert refused.value.status_code == 409
    assert refused.value.error == "receipt_unavailable"
    response = client.get(f"/v1/rewards/{receipt_id}")
    assert response.status_code == 409, response.text


# 5. P2: a status names only its own execution.


def test_another_executions_status_is_409_on_every_surface(tmp_path: Path):
    from openadapt_flow.execute.service import ExecuteServiceError

    client, store = _client(tmp_path)
    a = _seal(client, "caller_key_status_a01").receipt["execution_id"]
    b = _seal(client, "caller_key_status_b01").receipt["execution_id"]
    executions = tmp_path / "executions"
    shutil.copy(executions / b / "status.json", executions / a / "status.json")
    http = client.get(f"/v1/executions/{a}")
    assert http.status_code == 409, http.text
    assert http.json()["error"] == "status_unavailable"
    result = _mcp(client, "get_execution", a)
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"])["error"] == "status_unavailable"
    with pytest.raises(ExecuteServiceError) as refused:
        store.get_status(a)
    assert refused.value.status_code == 409
    assert store.get_status(b).execution_id == b
