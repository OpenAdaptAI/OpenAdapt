"""Codex R32: the issuer's role is signed into every Execute seal and reward
envelope and verified on every read, every stored reward signature is
checked whichever key made it, an unreadable status is 409 on every surface,
MCP receipts carry their verified provenance, and an evicted older publisher
can never write its pid into a newer holder's lock."""

from __future__ import annotations

import base64
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from openadapt_flow.execute import keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    DEMO_KEY_DIR,
    fingerprint_of,
    key_dir,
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
from .test_execute_seal_integrity import _mcp_receipt, _refused_everywhere  # noqa: E402


def _real_client(tmp_path: Path) -> tuple[Any, Any]:
    def runner(admission, request, run_dir):
        return _verified(request, demo_app=False)

    return _client(
        tmp_path,
        seed_admissions=(*mockmed_admissions(), _real_admission()),
        runner=runner,
    )


def _mcp(client: Any, name: str, execution_id: str) -> dict[str, Any]:
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {"execution_id": execution_id}},
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


# 1. P1: a seal's signing era is signed into it, never read from the index.


@pytest.mark.parametrize("index", ["rebuilt", "deleted"])
def test_a_pre_upgrade_seal_is_refused_whatever_its_index_says(
    tmp_path: Path, index: str
):
    """main signed a synthetic run with the worker key and no role binding.
    Rebuilding seal-index.json to name the worker key as an ordinary issuer,
    or deleting it, never makes that seal servable."""
    from openadapt_flow.execute.service import _canonical_json

    client, store = _real_client(tmp_path)
    seal = _seal(client, f"caller_key_era_{index}")
    directory = tmp_path / "executions" / seal.receipt["execution_id"]
    stored = json.loads((directory / "seal.json").read_text(encoding="utf-8"))
    stored["issuer_key_fingerprint"] = store.fingerprint
    stored["signature"] = keys.sign_bytes(
        store._key, _canonical_json(stored["receipt"])
    )
    stored.pop("role_signature", None)
    (directory / "seal.json").write_text(json.dumps(stored), encoding="utf-8")
    if index == "rebuilt":
        (directory / "seal-index.json").write_text(
            json.dumps(
                {
                    "receipt_id": seal.receipt["receipt_id"],
                    "execution_id": seal.receipt["execution_id"],
                    "demo": False,
                    "issuer_key_fingerprint": store.fingerprint,
                }
            ),
            encoding="utf-8",
        )
    else:
        (directory / "seal-index.json").unlink()
    upgraded, fresh = _real_client(tmp_path)
    _refused_everywhere(
        upgraded, fresh, seal.receipt["execution_id"], seal.receipt["receipt_id"]
    )


def test_a_role_binding_answers_only_for_its_own_role_and_execution(tmp_path: Path):
    """A demo seal's role signature never vouches for it as ordinary, nor for
    the same receipt under another execution."""
    from openadapt_flow.execute.service import _canonical_json

    client, store = _real_client(tmp_path)
    demo = _seal(client, "caller_key_rolebind01")
    real = _seal(client, "caller_key_rolebind02", environment_id=REAL_ENVIRONMENT)
    directory = tmp_path / "executions" / demo.receipt["execution_id"]
    stored = json.loads((directory / "seal.json").read_text(encoding="utf-8"))
    # Re-signed receipt under the worker key, the demo binding left in place.
    stored["issuer_key_fingerprint"] = store.fingerprint
    stored["signature"] = keys.sign_bytes(
        store._key, _canonical_json(stored["receipt"])
    )
    (directory / "seal.json").write_text(json.dumps(stored), encoding="utf-8")
    index = json.loads((directory / "seal-index.json").read_text(encoding="utf-8"))
    index.update(demo=False, issuer_key_fingerprint=store.fingerprint)
    (directory / "seal-index.json").write_text(json.dumps(index), encoding="utf-8")
    _refused_everywhere(
        client, store, demo.receipt["execution_id"], demo.receipt["receipt_id"]
    )
    for seal, expected in ((demo, True), (real, False)):
        assert keys.verify_role_binding(
            (store._demo_key if expected else store._key).public_key(),
            seal.role_signature,
            demo=expected,
            receipt_id=seal.receipt["receipt_id"],
            execution_id=seal.receipt["execution_id"],
        )
        assert not keys.verify_role_binding(
            (store._demo_key if expected else store._key).public_key(),
            seal.role_signature,
            demo=not expected,
            receipt_id=seal.receipt["receipt_id"],
            execution_id=seal.receipt["execution_id"],
        )


# 2 and 3. P1/P2: every served reward envelope is verified under its issuer's
# recorded role, whichever key signed it.


def _reward_worker(data: Path, token: str = "test-token") -> tuple[Any, Any]:
    from fastapi.testclient import TestClient

    from openadapt_flow.mockmed.reward_seed import seed_mockmed
    from openadapt_flow.reward.serve import create_app
    from openadapt_flow.reward.worker import RewardWorker

    bundle = data / "contracts" / "mockmed"
    if not bundle.is_dir():
        key = load_or_create_private_key(data)
        seed_mockmed(data, key, "self_signed:" + fingerprint_of(key.public_key()))
    worker = RewardWorker(bundle, data, token=token)
    client = TestClient(create_app(worker))
    client.headers["Authorization"] = f"Bearer {token}"
    return worker, client


def _scored(worker: Any, data: Path, episode_id: str) -> str:
    from openadapt_flow.mockmed.reward_seed import (
        MOCKMED_HONEST_PATIENT,
        mockmed_episode,
        write_mockmed_encounter,
    )

    worker.begin_episode(episode_id, {"patient_id": MOCKMED_HONEST_PATIENT})
    write_mockmed_encounter(data / "mockmed" / "records.db", MOCKMED_HONEST_PATIENT)
    envelope = worker.score_episode(
        mockmed_episode(
            MOCKMED_HONEST_PATIENT,
            episode_id=episode_id,
            contract_digest=worker.contract.digest,
        )
    )
    return str(envelope["receipt"]["receipt_id"])


def _resign_reward(path: Path, key: Any, *, role_signature: Any) -> None:
    """Re-sign a stored envelope's receipt with ``key``, as main's worker
    signed every reward, and set (or drop) its role signature."""
    from openadapt_types.process_capability import canonical_json_bytes
    from openadapt_types.reward import RewardEvidenceReceiptV1

    stored = json.loads(path.read_text(encoding="utf-8"))
    fingerprint = fingerprint_of(key.public_key())
    receipt = dict(stored["receipt"], issuer_key_id="self_signed:" + fingerprint)
    unsigned = RewardEvidenceReceiptV1.model_validate(receipt).unsigned_payload()
    receipt["signature"] = base64.b64encode(
        key.sign(canonical_json_bytes(unsigned))
    ).decode("ascii")
    stored.update(receipt=receipt, issuer_key_fingerprint=fingerprint)
    stored.pop("role_signature", None)
    if role_signature is not None:
        stored["role_signature"] = role_signature
    path.write_text(json.dumps(stored), encoding="utf-8")


@pytest.mark.parametrize("binding", ["none", "ordinary"])
def test_a_synthetic_reward_signed_by_the_worker_key_is_refused(
    tmp_path: Path, binding: str
):
    """main signed a synthetic reward with the ordinary worker key. Reopened
    on the same data dir it is refused, never served under that key."""
    from openadapt_flow.reward.worker import RewardWorkerError

    data = tmp_path / "reward"
    worker, client = _reward_worker(data)
    assert worker.synthetic_app
    receipt_id = _scored(worker, data, "episode_legacy_01")
    ordinary = load_or_create_private_key(data)
    # An ordinary worker ran here too, so the key is archived as ordinary.
    archive = data / "issuers"
    archive.mkdir(exist_ok=True)
    (
        archive / (fingerprint_of(ordinary.public_key()).split(":", 1)[1] + ".json")
    ).write_text(
        json.dumps(
            {"demo": False, "public_key_hex": keys._pub_line(ordinary).decode().strip()}
        ),
        encoding="ascii",
    )
    _resign_reward(
        data / "rewards" / receipt_id / "envelope.json",
        ordinary,
        role_signature=(
            keys.sign_role_binding(ordinary, demo=False, receipt_id=receipt_id)
            if binding == "ordinary"
            else None
        ),
    )
    reopened, reopened_client = _reward_worker(data)
    response = reopened_client.get(f"/v1/rewards/{receipt_id}")
    assert response.status_code == 409, response.text
    assert response.json()["error"] == "receipt_unavailable"
    with pytest.raises(RewardWorkerError) as refused:
        reopened.get_receipt(receipt_id)
    assert refused.value.status_code == 409


def test_a_rotated_reward_signer_is_still_verified_and_labelled(tmp_path: Path):
    """A reward signed by a demo key since replaced is served under that key
    and labelled demo; a damaged one is refused, never skipped."""
    data = tmp_path / "reward"
    worker, _ = _reward_worker(data)
    receipt_id = _scored(worker, data, "episode_rotated_01")
    old = worker.fingerprint
    shutil.rmtree(key_dir(data / DEMO_KEY_DIR))
    rotated, client = _reward_worker(data)
    assert rotated.fingerprint != old
    served = client.get(f"/v1/rewards/{receipt_id}")
    assert served.status_code == 200, served.text
    assert served.headers["X-OpenAdapt-Issuer-Fingerprint"] == old
    path = data / "rewards" / receipt_id / "envelope.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["receipt"]["scalar_reward"] = 999.0
    path.write_text(json.dumps(stored), encoding="utf-8")
    damaged = client.get(f"/v1/rewards/{receipt_id}")
    assert damaged.status_code == 409, damaged.text
    assert "X-OpenAdapt-Issuer-Fingerprint" not in damaged.headers
    path.write_text(json.dumps(served.json()), encoding="utf-8")
    again = client.get(f"/v1/rewards/{receipt_id}")
    assert again.status_code == 200, again.text
    assert again.headers["X-OpenAdapt-Demo"] == "synthetic-demo-app"
    assert again.json()["role_signature"].startswith("ed25519:")


# 4. P2: an unreadable status is 409 on every surface, never a 500.


@pytest.mark.parametrize("damage", ["no-outcome", "too-deep"])
def test_an_unreadable_status_is_409_on_every_surface(tmp_path: Path, damage: str):
    from openadapt_flow.execute.service import ExecuteServiceError

    client, store = _client(tmp_path)
    seal = _seal(client, f"caller_key_status_{damage[:6]}")
    execution_id = seal.receipt["execution_id"]
    path = tmp_path / "executions" / execution_id / "status.json"
    if damage == "no-outcome":
        status = json.loads(path.read_text(encoding="utf-8"))
        del status["terminal_outcome"]
        path.write_text(json.dumps(status), encoding="utf-8")
    else:
        path.write_text("[" * 200_000 + "]" * 200_000, encoding="utf-8")
    http = client.get(f"/v1/executions/{execution_id}")
    assert http.status_code == 409, http.text
    assert http.json()["error"] == "status_unavailable"
    result = _mcp(client, "get_execution", execution_id)
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"])["error"] == "status_unavailable"
    with pytest.raises(ExecuteServiceError) as refused:
        store.get_status(execution_id)
    assert refused.value.status_code == 409
    _refused_everywhere(client, store, execution_id, execution_id)


# 5. P2: MCP receipts carry the provenance the HTTP headers carry.


def test_the_mcp_receipt_carries_its_verified_issuer_and_role(tmp_path: Path):
    client, store = _real_client(tmp_path)
    demo = _seal(client, "caller_key_mcpmeta001")
    real = _seal(client, "caller_key_mcpmeta002", environment_id=REAL_ENVIRONMENT)
    for seal, expected in ((demo, True), (real, False)):
        execution_id = seal.receipt["execution_id"]
        http = client.get(f"/v1/executions/{execution_id}/receipt")
        result = _mcp_receipt(client, execution_id)["result"]
        assert "isError" not in result
        assert json.loads(result["content"][0]["text"]) == http.json()
        assert result["_meta"] == {
            "issuer_key_fingerprint": http.headers["X-OpenAdapt-Issuer-Fingerprint"],
            "demo": expected,
        }
        assert result["_meta"]["issuer_key_fingerprint"] == (
            store.demo_fingerprint if expected else store.fingerprint
        )


# 6. P2: an evicted older publisher never writes its pid into this lock.


def _legacy_resume(lock_dir: Path) -> None:
    """What an older publisher does after its ``mkdir``: write ``pid.tmp``,
    rename it to ``pid``, and on any failure delete the directory."""
    tmp = lock_dir / "pid.tmp"
    try:
        tmp.write_text(str(os.getpid()), encoding="ascii")
        os.replace(tmp, lock_dir / "pid")
    except BaseException:
        shutil.rmtree(lock_dir, ignore_errors=True)
        raise


def test_an_evicted_legacy_publisher_never_joins_a_newer_lock(
    tmp_path: Path, monkeypatch
):
    lock = tmp_path / "ed25519.pem.publish.lock"
    os.mkdir(lock)  # the older publisher's mkdir; it pauses here
    real_time = keys.time.time
    monkeypatch.setattr(keys.time, "time", lambda: real_time() + 3600)
    keys._break_stale_lock(lock)  # empty past the window: evicted
    monkeypatch.setattr(keys.time, "time", real_time)
    assert not lock.exists()
    token = keys._acquire_owned_dir(lock)
    assert token is not None
    with pytest.raises(OSError):  # EISDIR, or access denied on Windows
        _legacy_resume(lock)
    assert not (lock / "pid").is_file()
    assert (lock / token).is_file()  # its cleanup left the owner file
    # Its cleanup could not empty the lock, so it is still held.
    assert lock.is_dir()
    assert keys._acquire_owned_dir(lock) is None
    keys._break_stale_lock(lock)
    assert lock.is_dir()
    keys._release_owned_dir(lock, token)
    assert not lock.exists()


def test_a_dead_holders_lock_with_placeholders_is_recovered(tmp_path: Path):
    import subprocess
    import sys

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    lock = tmp_path / "ed25519.pem.publish.lock"
    token = keys._acquire_owned_dir(lock)
    assert token is not None
    os.chmod(lock, 0o700)
    os.rename(lock / token, lock / f"owner.{child.pid}.dead")
    os.chmod(lock, 0o500)  # as the dead holder left it
    keys._break_stale_lock(lock)
    assert not lock.exists()
