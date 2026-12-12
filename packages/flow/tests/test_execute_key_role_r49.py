"""Codex R49: every name for one encrypted run takes one lock; a Seal covers
the report as it is under that lock; a retried Seal is returned only when
the key in scope signed it and it verifies; a receipt, Seal or durable
manifest the sealed index records is never "none" when gone; a stale lock
is cleared only while its name still names the directory inspected, by
descriptor or (without one) by identity; a denied listing in our own new
lock is raised; a reward bundle's marker is never taken from a caller's
context; a FIFO at ``seal.json`` or ``receipt.json`` never blocks the
publisher; and a run lock that can't be taken is a ``LocalSealError``."""

from __future__ import annotations

import base64
import errno
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey,
)

from openadapt_flow import (  # noqa: E402
    _receipt_run_dir,
    _receipt_statement,
    offline_seal,
    receipt_record,
    sealed_set,
)
from openadapt_flow.execute import _key_lock, keys  # noqa: E402
from openadapt_flow.offline_seal import (  # noqa: E402
    SEAL_FILE,
    LocalSealError,
    ManifestUnreadable,
    seal_run,
)
from openadapt_flow.receipt_record import (  # noqa: E402
    ReceiptRecordError,
    write_receipt_record,
)
from openadapt_flow.seal_keys import SoftwareSigner  # noqa: E402

from .test_execute_key_role_r44 import _dead_pid  # noqa: E402
from .test_execute_key_role_r47 import _bundle  # noqa: E402
from .test_execute_key_role_r48 import (  # noqa: E402
    _plain_run,
    _sealed_run_with_receipt,
)
from .test_handoff import REPORT  # noqa: E402
from .test_synthetic_receipts import _encrypted_env  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_NOT_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything"
)


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "seal-home"
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(home))
    for name in ("OPENADAPT_SEAL_KEY", "OPENADAPT_SEAL_KEY_FILE", "OPENADAPT_RECEIPT"):
        monkeypatch.delenv(name, raising=False)
    return home


def _signer() -> SoftwareSigner:
    return SoftwareSigner(Ed25519PrivateKey.generate(), "generated")


def _in_thread(call, timeout: float = 10.0):
    """``call``'s outcome (value or exception), or ``"blocked"`` while it is
    still running after ``timeout`` (left behind as a daemon thread)."""
    outcome: list[object] = []

    def run() -> None:
        try:
            outcome.append(call())
        except Exception as exc:  # recorded for the assertions
            outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout)
    return outcome[0] if outcome else "blocked"


# 1. P1: every name for one physical run selects one side lock.


def _aliases(tmp_path: Path) -> list[tuple[Path, Path]]:
    real = tmp_path / "run"
    real.mkdir()
    link = tmp_path / "alias"
    link.symlink_to(real, target_is_directory=True)
    pairs = [(real, link)]
    resolved = str(real.resolve())
    if resolved.startswith("/private/var/") and Path("/var").resolve() == Path(
        "/private/var"
    ):
        pairs.append((Path(resolved), Path(resolved[len("/private") :])))
    return pairs


@_POSIX
def test_every_name_for_one_run_takes_one_side_lock(tmp_path, monkeypatch):
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    try:
        for real, alias in _aliases(tmp_path):
            assert os.path.samefile(real, alias)
            held, release = threading.Event(), threading.Event()

            def hold(path: Path = real) -> None:
                with sealed_set.side_lock(path, "receipt"):
                    held.set()
                    assert release.wait(20)

            holder = threading.Thread(target=hold, daemon=True)
            holder.start()
            assert held.wait(10)
            taken = threading.Event()

            def take(path: Path = alias) -> None:
                with sealed_set.side_lock(path, "receipt"):
                    taken.set()

            taker = threading.Thread(target=take, daemon=True)
            taker.start()
            # Without one lock for both names, the alias is taken at once.
            assert not taken.wait(1.0), (real, alias)
            release.set()
            holder.join(10)
            taker.join(10)
            assert taken.is_set()
    finally:
        at_rest._reset_for_tests()


# 2. P1: a report that changes while seal_run waits for the lock refuses.


@pytest.mark.parametrize(
    "change,code",
    [("report", "report_changed"), ("marker", "synthetic_run")],
)
def test_a_report_changed_while_waiting_for_the_lock_refuses(
    home, tmp_path, monkeypatch, change, code
):
    run = _plain_run(tmp_path)
    original = (run / "report.json").read_bytes()
    first_in, release, second_at = (threading.Event() for _ in range(3))
    real_build = receipt_record.build_statement
    real_lock = receipt_record.receipt_lock

    def build_statement(*args, **kwargs):
        result = real_build(*args, **kwargs)
        if threading.current_thread().name == "first":
            first_in.set()
            assert release.wait(20)
        return result

    def receipt_lock(run_dir):
        if threading.current_thread().name == "second":
            second_at.set()  # the report is read; the lock is next
        return real_lock(run_dir)

    monkeypatch.setattr(_receipt_statement, "build_statement", build_statement)
    monkeypatch.setattr(receipt_record, "receipt_lock", receipt_lock)
    monkeypatch.setattr(_receipt_run_dir, "receipt_lock", receipt_lock)
    outcomes: dict[str, object] = {}

    def run_as(name, call):
        try:
            outcomes[name] = call()
        except Exception as exc:  # recorded for the assertions
            outcomes[name] = exc

    one = threading.Thread(
        target=run_as,
        args=("first", lambda: write_receipt_record(run, home=home)),
        name="first",
    )
    one.start()
    assert first_in.wait(20)
    two = threading.Thread(
        target=run_as, args=("second", lambda: seal_run(run, home=home)), name="second"
    )
    two.start()
    assert second_at.wait(20)
    time.sleep(0.3)  # the seal is waiting on the receipt writer's lock
    if change == "report":
        changed = {**REPORT, "run_id": "changed-while-waiting"}
        (run / "report.json").write_text(json.dumps(changed, indent=2))
        assert (run / "report.json").read_bytes() != original
    else:
        # The same report bytes, but the run is now marked synthetic: it is
        # classified again under the lock.
        (run / offline_seal.LEGACY_SYNTHETIC_MARKER).write_text("", "utf-8")
        assert (run / "report.json").read_bytes() == original
    release.set()
    one.join(30)
    two.join(30)
    sealed = outcomes["second"]
    assert isinstance(sealed, LocalSealError), sealed
    assert sealed.code == code
    assert not (run / SEAL_FILE).exists()


# 3. P1: a retried Seal is returned only when the key in scope signed it.


def _foreign_seal(tmp_path: Path, home: Path, signer, name: str) -> dict:
    other = _plain_run(tmp_path, name)
    seal_run(other, home=home, signer=signer)
    return json.loads((other / SEAL_FILE).read_text())


@pytest.mark.parametrize("damage", ["other_key", "bad_signature"])
def test_a_retry_never_returns_another_keys_or_a_damaged_seal(home, tmp_path, damage):
    a, b = _signer(), _signer()
    run = _plain_run(tmp_path)
    write_receipt_record(run, signer=a, home=home)  # the receipt is A's
    if damage == "other_key":
        stored = _foreign_seal(tmp_path, home, b, "b")
        expected = "already_sealed"
    else:
        stored = _foreign_seal(tmp_path, home, a, "a")
        raw = bytearray(base64.b64decode(stored["signature"]))
        raw[0] ^= 0xFF
        stored["signature"] = base64.b64encode(bytes(raw)).decode("ascii")
        expected = "existing_seal_unreadable"
    (run / SEAL_FILE).write_text(json.dumps(stored, indent=2, sort_keys=True))
    with pytest.raises(LocalSealError) as refused:
        seal_run(run, home=home, signer=a)
    assert refused.value.code == expected


# 4. P1: a receipt writer never re-signs a partial restore.


def _sealed_run_with_seal(tmp_path: Path) -> Path:
    from openadapt_flow import crypto

    run = tmp_path / "sealed-seal"
    writer = sealed_set.SealedSetWriter(run, "run", crypto.resolve_key(None))
    writer.write("report.json", json.dumps(REPORT).encode())
    (run / SEAL_FILE).write_text("{}", "utf-8")
    writer.finalize(adopt_external=True)
    assert sealed_set.open_set(run).codec(SEAL_FILE) == "plain"
    return run


@pytest.mark.parametrize("gone", [SEAL_FILE, "receipt.json"])
def test_a_receipt_writer_refuses_a_recorded_file_that_is_gone(
    home, tmp_path, monkeypatch, gone
):
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    try:
        if gone == SEAL_FILE:
            run, code = _sealed_run_with_seal(tmp_path), "existing_seal_unreadable"
        else:
            run, code = _sealed_run_with_receipt(tmp_path), "receipt_unreadable"
        (run / gone).unlink()  # a partial restore
        assert sealed_set.open_set(run).recorded(gone)
        with pytest.raises(ReceiptRecordError) as refused:
            write_receipt_record(run, home=home)
        assert refused.value.code == code
        assert not (run / gone).exists()
    finally:
        at_rest._reset_for_tests()


# 5. P1: a durable manifest the sealed index records, gone, is unreadable.


def test_a_recorded_manifest_that_is_gone_is_unreadable(home, tmp_path, monkeypatch):
    from openadapt_flow import at_rest, crypto
    from openadapt_flow.runtime.durable.checkpoint import (
        ENC_SUFFIX,
        MANIFEST_FILENAME,
        CheckpointStore,
        RunManifest,
    )

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = tmp_path / "sealed-manifest"
        writer = sealed_set.SealedSetWriter(run, "run", crypto.resolve_key(None))
        writer.write("report.json", json.dumps(REPORT).encode())
        CheckpointStore(run).write_manifest(
            RunManifest(workflow_name="w", bundle_dir=str(run), synthetic_app=True)
        )
        writer.finalize(adopt_external=True)
        rel = f"checkpoints/{MANIFEST_FILENAME}{ENC_SUFFIX}"
        assert (run / rel).is_file()
        assert sealed_set.open_set(run).recorded(rel)
        (run / rel).unlink()  # a partial restore
        assert sealed_set.open_set(run).recorded(rel)
        with pytest.raises(ManifestUnreadable):
            offline_seal.run_is_synthetic(run)
        with pytest.raises(LocalSealError) as refused:
            seal_run(run, home=home)
        assert refused.value.code == "manifest_unreadable"
        assert not (run / SEAL_FILE).exists()
    finally:
        at_rest._reset_for_tests()


# 6. P1: a stale lock is cleared only while its name names the one inspected.


def _swap(lock_dir: Path, *, pid: str | None = None) -> None:
    """Another waiter clears the inspected lock (kept elsewhere, so its
    inode is not reused) and a new holder makes one at the same name."""
    lock_dir.rename(lock_dir.with_name("inspected"))
    lock_dir.mkdir()
    if pid is not None:
        (lock_dir / "pid").write_text(pid, "ascii")


@_POSIX
@pytest.mark.parametrize("by_fd", [False, True])
def test_a_swap_after_the_identity_check_keeps_the_new_lock(
    tmp_path, monkeypatch, by_fd
):
    lock_dir = tmp_path / ".key-role.lock"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text(str(_dead_pid()), "ascii")
    real = keys._Lock.is_held_generation
    swapped: list[int] = []

    def is_held_generation(self) -> bool:
        result = real(self)
        if result and not swapped:
            # A new holder between its mkdir and its owner file: empty.
            _swap(lock_dir)
            swapped.append(lock_dir.lstat().st_ino)
        return result

    monkeypatch.setattr(keys._Lock, "is_held_generation", is_held_generation)
    parent_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY) if by_fd else None
    try:
        keys._break_stale_lock(lock_dir, dir_fd=parent_fd)
    finally:
        if parent_fd is not None:
            os.close(parent_fd)
    assert swapped
    assert lock_dir.is_dir() and lock_dir.lstat().st_ino == swapped[0]


@_POSIX
def test_without_a_descriptor_a_swapped_lock_is_never_touched(tmp_path, monkeypatch):
    monkeypatch.setattr(_key_lock, "_LOCK_AT", False)
    lock_dir = tmp_path / ".key-role.lock"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text(str(_dead_pid()), "ascii")
    fresh = str(_dead_pid())
    swapped: list[bool] = []

    def pid_alive(pid: int) -> bool:
        if not swapped:
            _swap(lock_dir, pid=fresh)
            swapped.append(True)
        return False

    monkeypatch.setattr(_key_lock, "_pid_alive", pid_alive)
    keys._break_stale_lock(lock_dir)
    assert swapped
    assert (lock_dir / "pid").read_text("ascii") == fresh


# 7. P2: a denied listing in the lock we just made is raised.


@_POSIX
def test_a_denied_listing_in_our_new_lock_raises(tmp_path, monkeypatch):
    lock_dir = tmp_path / ".key-role.lock"
    real = keys._Lock.listdir

    def listdir(self):
        if sys._getframe(1).f_code.co_name in ("_acquire_owned_dir", "_held_by_other"):
            raise PermissionError(errno.EACCES, "denied", str(self.path))
        return real(self)

    monkeypatch.setattr(keys._Lock, "listdir", listdir)
    with pytest.raises(PermissionError):
        keys._acquire_owned_dir(lock_dir)
    assert not lock_dir.exists()


# 8. P2: a caller's validation context never stands in for the marker.


def test_a_callers_context_never_overrides_the_marker(tmp_path: Path):
    from openadapt_flow.reward import models
    from openadapt_flow.reward.models import SYNTHETIC_APP_FILE, RewardBundle

    contract = _bundle(tmp_path, "environment_independent")
    (contract / SYNTHETIC_APP_FILE).write_text('{"synthetic_app": true}', "utf-8")
    loaded = RewardBundle.load(contract)
    assert loaded.synthetic_app is True
    fields = {
        "directory": loaded.directory,
        "contract": loaded.contract,
        "required_effects": loaded.required_effects,
        "forbidden_effects": loaded.forbidden_effects,
        "oracle": loaded.oracle,
    }
    forged = RewardBundle.model_validate(fields, context={"synthetic_marker": False})
    assert forged.synthetic_app is True
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    other_dir = RewardBundle.model_validate(
        fields, context={models._LOAD_MARKER_TOKEN: (elsewhere.resolve(), False)}
    )
    assert other_dir.synthetic_app is True


# 9. P2: a FIFO at seal.json or receipt.json never blocks the publisher.


@_POSIX
@pytest.mark.parametrize(
    "fifo,publish,code",
    [
        (SEAL_FILE, "receipt", "existing_seal_unreadable"),
        (SEAL_FILE, "seal", "existing_seal_unreadable"),
        ("receipt.json", "seal", "receipt_unreadable"),
    ],
)
def test_a_fifo_never_blocks_the_publisher(home, tmp_path, fifo, publish, code):
    run = _plain_run(tmp_path)
    os.mkfifo(run / fifo)
    if publish == "receipt":
        outcome = _in_thread(lambda: write_receipt_record(run, home=home))
        assert isinstance(outcome, ReceiptRecordError), outcome
    else:
        outcome = _in_thread(lambda: seal_run(run, home=home))
        assert isinstance(outcome, LocalSealError), outcome
    assert outcome.code == code


# 10. P2: a run lock that can't be taken is a LocalSealError.


@_POSIX
@_NOT_ROOT
def test_a_run_lock_that_cant_be_taken_is_a_local_seal_error(home, tmp_path):
    run = _plain_run(tmp_path)
    run.chmod(0o300)  # files reachable by name, the directory not listable
    try:
        with pytest.raises(LocalSealError) as refused:
            seal_run(run, home=home)
    finally:
        run.chmod(0o700)
    assert refused.value.code == "run_lock_unreadable"
    assert not (run / SEAL_FILE).exists()
    shutil.rmtree(run)


@_POSIX
@_NOT_ROOT
def test_the_cli_names_a_run_lock_that_cant_be_taken(home, tmp_path, capsys):
    import argparse

    from openadapt_flow import cli_local_seal

    run = _plain_run(tmp_path)
    parser = argparse.ArgumentParser()
    cli_local_seal.register(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(["local-seal", "--home", str(home), "run", str(run)])
    run.chmod(0o300)
    try:
        code = args.func(args)
    finally:
        run.chmod(0o700)
    assert code == 1
    assert "not sealed: run_lock_unreadable" in capsys.readouterr().err
    assert not (run / SEAL_FILE).exists()
    shutil.rmtree(run)
