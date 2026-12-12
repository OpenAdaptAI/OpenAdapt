"""Codex R34: a key's role is bound inside its own key directory, a role
record is published only by exclusive create and never replaced (not on a
race, not when it cannot be read), publication stops where no non-replacing
rename exists, Reward ``/health`` names its signer's demo role, and a reward
GET serves exactly the receipt whose signature verified."""

from __future__ import annotations

import ctypes
import errno
import json
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from openadapt_flow.execute import _key_files, keys  # noqa: E402
from openadapt_flow.execute.keys import (  # noqa: E402
    DEMO_KEY_DIR,
    archived_issuer,
    bind_key_role,
    fingerprint_of,
    load_or_create_private_key,
    remember_issuer,
)

from .test_execute_demo_key import REAL_ENVIRONMENT  # noqa: E402
from .test_execute_role_binding import _reward_worker, _scored  # noqa: E402


def _ordinary_contract(path: Path, data: Path, key: keys.Ed25519PrivateKey) -> Path:
    from openadapt_flow.mockmed.reward_seed import _SEED_BUNDLE_IDS, MOCKMED_QUERY
    from openadapt_flow.reward.bundle import write_bundle

    write_bundle(
        path,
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
    return path


# 1. P1: workers with different data dirs cannot give one key two roles.


def test_another_data_dirs_ordinary_worker_refuses_a_demo_key_dir(tmp_path: Path):
    from openadapt_flow.reward.worker import RewardWorker

    a, b = tmp_path / "a", tmp_path / "b"
    demo_worker, _ = _reward_worker(a)
    assert demo_worker.synthetic_app
    demo_key = load_or_create_private_key(a / DEMO_KEY_DIR)
    contract = _ordinary_contract(tmp_path / "real-contract", a, demo_key)
    with pytest.raises(ValueError):
        RewardWorker(contract, b, key_dir=a / DEMO_KEY_DIR)
    assert archived_issuer(b, demo_worker.fingerprint) is None
    archived = archived_issuer(a, demo_worker.fingerprint)
    assert archived is not None and archived[1] is True


def test_an_ordinary_worker_refuses_an_execute_demo_key_dir(tmp_path: Path):
    from openadapt_flow.execute.service import ExecuteService
    from openadapt_flow.reward.worker import RewardWorker

    execute = ExecuteService(tmp_path / "execute")
    demo_dir = tmp_path / "execute" / DEMO_KEY_DIR
    contract = _ordinary_contract(
        tmp_path / "real-contract",
        tmp_path / "reward",
        load_or_create_private_key(demo_dir),
    )
    with pytest.raises(ValueError):
        RewardWorker(contract, tmp_path / "reward", key_dir=demo_dir)
    assert archived_issuer(tmp_path / "reward", execute.demo_fingerprint) is None


def test_a_damaged_key_role_record_refuses_startup(tmp_path: Path):
    key = load_or_create_private_key(tmp_path)
    bind_key_role(tmp_path, key, demo=False)
    bind_key_role(tmp_path, key, demo=False)  # the same role again is fine
    role = keys.key_dir(tmp_path) / "ed25519.role.json"
    role.write_text("{not json", encoding="ascii")
    with pytest.raises(ValueError):
        bind_key_role(tmp_path, key, demo=False)
    assert role.read_text(encoding="ascii") == "{not json"


# 2. P1: concurrent first registration never accepts both roles.


def test_a_racing_first_registration_never_accepts_the_other_role(
    tmp_path: Path, monkeypatch
):
    """Both callers find no record; the rival publishes its role while this
    caller is still writing. This caller must be refused, never replace."""
    key = keys.Ed25519PrivateKey.generate()
    real_write_new = keys._write_new
    rival: list[BaseException | None] = []

    def write_new(path: Path, data: bytes, *, mode: int) -> None:
        if not rival:
            rival.append(None)
            thread = threading.Thread(
                target=lambda: remember_issuer(tmp_path, key, demo=False)
            )
            thread.start()
            thread.join()
        real_write_new(path, data, mode=mode)

    monkeypatch.setattr(_key_files, "_write_new", write_new)
    with pytest.raises(ValueError):
        remember_issuer(tmp_path, key, demo=True)
    archived = archived_issuer(tmp_path, fingerprint_of(key.public_key()))
    assert archived is not None and archived[1] is False


# 3. P2: an unreadable record is refused, never treated as absent.


def test_an_unreadable_issuer_record_is_never_replaced(tmp_path: Path, monkeypatch):
    key = keys.Ed25519PrivateKey.generate()
    remember_issuer(tmp_path, key, demo=True)
    record = keys._issuer_path(tmp_path, fingerprint_of(key.public_key()))
    before = record.read_bytes()

    def denied(real):
        def read(self: Path, *a, **k):
            if self == record:
                raise PermissionError(errno.EACCES, "denied", str(self))
            return real(self, *a, **k)

        return read

    monkeypatch.setattr(Path, "read_bytes", denied(Path.read_bytes))
    monkeypatch.setattr(Path, "read_text", denied(Path.read_text))
    with pytest.raises(ValueError):
        remember_issuer(tmp_path, key, demo=False)
    monkeypatch.undo()
    assert record.read_bytes() == before


# 4. P2: no non-replacing rename means no publication, never a replace.


class _NoExclusiveRename:
    def renamex_np(self, *args: object) -> int:
        return -1


def test_an_unsupported_exclusive_rename_raises_rather_than_replaces(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(sys, "platform", "linux")  # the libc path, anywhere
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: _NoExclusiveRename())
    monkeypatch.setattr(ctypes, "get_errno", lambda: errno.ENOTSUP)
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_bytes(b"new")
    dst.write_bytes(b"winner")
    with pytest.raises(OSError) as raised:
        keys._rename_noreplace(src, dst)
    assert raised.value.errno == errno.ENOTSUP
    assert dst.read_bytes() == b"winner" and src.read_bytes() == b"new"


def test_publication_stops_without_links_or_an_exclusive_rename(
    tmp_path: Path, monkeypatch
):
    def no_link(*a, **k):
        raise OSError(errno.ENOTSUP, "hard links unsupported")

    monkeypatch.setattr(keys.os, "link", no_link)
    monkeypatch.setattr(sys, "platform", "linux")  # the libc path, anywhere
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: _NoExclusiveRename())
    monkeypatch.setattr(ctypes, "get_errno", lambda: errno.EOPNOTSUPP)
    final = tmp_path / "ed25519.pem"
    with pytest.raises(OSError):
        keys._publish_exclusive(final, b"key", mode=0o600)
    assert not final.exists()
    assert not list(tmp_path.glob("*.tmp"))


# 5. P2: Reward /health names the demo role of a demo signer.


def test_reward_health_names_the_demo_role(tmp_path: Path):
    worker, client = _reward_worker(tmp_path / "reward")
    assert worker.synthetic_app
    response = client.get("/health")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["issuer_key_fingerprint"] == worker.fingerprint
    assert body["demo"] is True
    assert response.headers["X-OpenAdapt-Demo"] == "synthetic-demo-app"


# 6. P2: a reward GET serves exactly the receipt whose signature verified.


@pytest.mark.parametrize(
    "edit",
    [
        lambda receipt: receipt.pop("schema_version"),
        lambda receipt: receipt.update(scalar_reward=int(receipt["scalar_reward"])),
    ],
    ids=["missing_default", "coerced_type"],
)
def test_a_stored_receipt_differing_from_its_verified_form_is_409(tmp_path: Path, edit):
    from openadapt_flow.reward.worker import RewardWorkerError

    data = tmp_path / "reward"
    worker, client = _reward_worker(data)
    receipt_id = _scored(worker, data, "episode_canonical_01")
    path = data / "rewards" / receipt_id / "envelope.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    edit(stored["receipt"])
    path.write_text(json.dumps(stored), encoding="utf-8")
    response = client.get(f"/v1/rewards/{receipt_id}")
    assert response.status_code == 409, response.text
    assert response.json()["error"] == "receipt_unavailable"
    with pytest.raises(RewardWorkerError) as refused:
        worker.get_receipt(receipt_id)
    assert refused.value.status_code == 409
