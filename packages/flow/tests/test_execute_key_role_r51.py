"""Codex R51: no symlink or ``..`` inside a sealed set ever leads a write out
of it (in plaintext above all), and a run reached through a directory alias
finds its writer; every replacement of ``report.json`` waits for the run's
receipt lock; that lock is a file beside the physical run, the same whatever
each process's lock directory, at-rest home, ``TMPDIR`` or ``HOME``; a read-
only parent never hides a live role lock; a Seal retry records an unindexed
``seal.json``; no signer reads a report by a blocking open; and dead-staging
cleanup never follows a symlink."""

from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
import textwrap
import threading
import types
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("openadapt_types.execute")

from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey,
)

from openadapt_flow import offline_seal, receipt_record, sealed_set  # noqa: E402
from openadapt_flow.execute import _key_lock, keys  # noqa: E402
from openadapt_flow.offline_seal import (  # noqa: E402
    SEAL_FILE,
    LocalSealError,
    seal_run,
)
from openadapt_flow.receipt_record import (  # noqa: E402
    ReceiptRecordError,
    write_receipt_record,
)
from openadapt_flow.seal_keys import SoftwareSigner  # noqa: E402

from .test_execute_key_role_r44 import _dead_pid  # noqa: E402
from .test_execute_key_role_r48 import _plain_run  # noqa: E402
from .test_execute_key_role_r49 import _in_thread  # noqa: E402
from .test_synthetic_receipts import _encrypted_env, _encrypted_run  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_NOT_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes anywhere"
)


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "seal-home"
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(home))
    for name in ("OPENADAPT_SEAL_KEY", "OPENADAPT_SEAL_KEY_FILE", "OPENADAPT_RECEIPT"):
        monkeypatch.delenv(name, raising=False)
    return home


@pytest.fixture()
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


def _signer() -> SoftwareSigner:
    return SoftwareSigner(Ed25519PrivateKey.generate(), "generated")


def _key() -> str:
    from openadapt_flow import crypto

    return crypto.resolve_key(None)


# 1. P1: a directory symlink inside a sealed set never leads a write out of
# it, finished set or active writer, through every entry point.


@_POSIX
@pytest.mark.parametrize("state", ["finished", "writing"])
def test_an_escaping_directory_link_writes_no_plaintext(tmp_path, encrypted, state):
    outside = tmp_path / "outside"
    outside.mkdir()
    run = tmp_path / "run"

    def attempt() -> None:
        (run / "steps").symlink_to(outside, target_is_directory=True)
        for path in (run / "steps" / "s1_before.png", run / "steps" / "x" / "y.png"):
            with pytest.raises(sealed_set.SealedSetError):
                sealed_set.write_bytes(path, b"\x89PNG plaintext frame")
            with pytest.raises(sealed_set.SealedSetError):
                sealed_set.read_bytes(path)
        # The replayer's own frame writer goes through the same lookup.
        from openadapt_flow.runtime.replayer import Replayer

        stub = types.SimpleNamespace(_execution_workflow_snapshot=None)
        with pytest.raises(sealed_set.SealedSetError):
            Replayer._save_step_png(stub, run, "s1", "before", b"\x89PNG frame")
        with pytest.raises(sealed_set.SealedSetError):
            sealed_set.write_bytes(run / "sub" / ".." / ".." / "x.png", b"plain")

    if state == "finished":
        _encrypted_run(tmp_path, "run")
        attempt()
    else:
        with pytest.raises(sealed_set.SealedSetError):
            with sealed_set.writing(run, "run", _key()):
                sealed_set.write_bytes(run / "report.json", b"{}")
                attempt()
                raise sealed_set.SealedSetError("checked")
    assert list(outside.iterdir()) == []  # not one plaintext byte outside
    assert not (tmp_path / "x.png").exists()


@_POSIX
def test_a_link_above_the_set_still_reaches_it(tmp_path, encrypted):
    """Above the root every component is resolved: ``alias/report.json``
    is the run's own report, sealed."""
    run = _encrypted_run(tmp_path, "run")
    alias = tmp_path / "alias"
    alias.symlink_to(run, target_is_directory=True)
    assert sealed_set.sealed_root(alias / "report.json") == run.resolve()
    sealed_set.write_bytes(alias / "steps" / "a.png", b"frame")
    assert not (run / "steps" / "a.png").exists()  # ciphertext only
    assert sealed_set.read_bytes(run / "steps" / "a.png") == b"frame"


# 6. P2: a writer opened through a directory alias is found through it and
# through the physical path alike.


@_POSIX
@pytest.mark.parametrize("opened", ["alias", "physical"])
def test_a_run_reached_by_a_directory_alias_finds_its_writer(
    tmp_path, encrypted, opened
):
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    root = alias if opened == "alias" else real
    with sealed_set.writing(root, "run", _key()) as writer:
        for spelling in (alias, real, alias / "steps" / ".." / ".." / "alias"):
            assert sealed_set.active_writer(spelling) is writer
            assert sealed_set.is_dir(spelling)
        sealed_set.write_bytes(alias / "report.json", b'{"via": "alias"}')
        sealed_set.write_bytes(real / "steps" / "a.png", b"frame")
        assert sealed_set.resolve(alias / "report.json")[2] is writer
        listed = sealed_set.list_files(alias)
        assert Path(os.path.realpath(real)) / "report.json" in listed
    assert not (real / "report.json").exists()
    opened_set = sealed_set.open_set(real)
    assert opened_set.read_bytes("report.json") == b'{"via": "alias"}'
    assert opened_set.read_bytes("steps/a.png") == b"frame"


# 2. P1: every replacement of report.json waits for the run's receipt lock.


def _held(run: Path):
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with receipt_record.receipt_lock(run):
            held.set()
            assert release.wait(30)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert held.wait(10)
    return holder, release


@pytest.mark.parametrize("kind", ["plain", "encrypted"])
def test_a_resume_promotion_waits_for_the_receipt_lock(tmp_path, monkeypatch, kind):
    from openadapt_flow import at_rest
    from openadapt_flow.ir import RunReport

    if kind == "encrypted":
        _encrypted_env(tmp_path, monkeypatch)
        run = _encrypted_run(tmp_path, "run")
    else:
        run = _plain_run(tmp_path)
    try:
        before = receipt_record.report_bytes_or_refuse(run)
        candidate = RunReport(workflow_name="resumed", started_at="t").save(
            run, filename=".report.terminal-candidate.json"
        )
        holder, release = _held(run)
        done = threading.Event()

        def promote() -> None:
            receipt_record.promote_report(run, candidate)
            done.set()

        promoter = threading.Thread(target=promote, daemon=True)
        promoter.start()
        assert not done.wait(1.0)  # waits for the Seal in flight
        assert receipt_record.report_bytes_or_refuse(run) == before
        release.set()
        holder.join(10)
        assert done.wait(20)
        assert b"resumed" in (receipt_record.report_bytes_or_refuse(run) or b"")
        assert not sealed_set.exists(candidate)
    finally:
        at_rest._reset_for_tests()


def test_the_replayer_promotes_through_the_locked_helper():
    import inspect

    from openadapt_flow.runtime import replayer

    source = inspect.getsource(replayer)
    # R54: installed and the pause consumed in one receipt-lock hold.
    assert "publish_terminal(\n" in source.split("prepare_terminal(")[1][:400]
    assert 'os.replace(candidate, run_dir / "report.json")' not in source


def test_an_attended_rejection_waits_for_the_receipt_lock(tmp_path):
    from openadapt_flow.ir import RunReport
    from openadapt_flow.runtime.durable import attended

    run = tmp_path / "run"
    RunReport(workflow_name="w", started_at="t").save(run)
    before = (run / "report.json").read_bytes()
    checkpoints = types.SimpleNamespace(
        cas_pending=lambda *args: None, model_digest=lambda pending: "digest"
    )
    checkpoints.bound_to = lambda _run: checkpoints
    pending = types.SimpleNamespace(model_copy=lambda update: None)
    holder, release = _held(run)
    outcome: list[object] = []
    rejecter = threading.Thread(
        target=lambda: outcome.append(
            attended._terminate_rejected_run(run, checkpoints, pending)
        ),
        daemon=True,
    )
    rejecter.start()
    rejecter.join(1.0)
    assert rejecter.is_alive()  # the canceled report waits for the Seal
    assert (run / "report.json").read_bytes() == before
    release.set()
    holder.join(10)
    rejecter.join(20)
    assert outcome and outcome[0] is not None
    assert json.loads((run / "report.json").read_text())["canceled"] is True


def test_a_cloud_receipt_attach_waits_for_the_receipt_lock(tmp_path):
    from openadapt_flow import cloud_seal

    run = tmp_path / "run"
    run.mkdir()
    (run / "report.json").write_text(json.dumps({"execution_outcome": "VERIFIED"}))
    holder, release = _held(run)
    attacher = threading.Thread(
        target=lambda: cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1"),
        daemon=True,
    )
    attacher.start()
    attacher.join(1.0)
    assert attacher.is_alive()
    assert "cloud_execution_id" not in json.loads((run / "report.json").read_text())
    release.set()
    holder.join(10)
    attacher.join(20)
    assert json.loads((run / "report.json").read_text())["cloud_execution_id"] == "e1"


# 3. P1: one encrypted run, one receipt lock, whatever each process's lock
# directory, at-rest home, TMPDIR and HOME.

_HOLD = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from openadapt_flow import receipt_record

    with receipt_record.receipt_lock(Path(sys.argv[1])):
        print("held", flush=True)
        sys.stdin.readline()
    """
)


@_POSIX
def test_two_environments_take_one_receipt_lock(tmp_path, encrypted, monkeypatch):
    import tempfile

    from openadapt_flow import at_rest

    run = _encrypted_run(tmp_path, "shared")
    places = {}
    for side in ("service", "cli"):
        for what in ("locks", "at-rest", "tmp", "home"):
            places[side, what] = tmp_path / side / what
            if what in ("tmp", "home"):
                places[side, what].mkdir(parents=True)
    env = {
        **os.environ,
        "OPENADAPT_SEALED_LOCK_DIR": str(places["service", "locks"]),
        at_rest.HOME_ENV: str(places["service", "at-rest"]),
        "TMPDIR": str(places["service", "tmp"]),
        "HOME": str(places["service", "home"]),
    }
    env["PYTHONPATH"] = os.pathsep.join(
        [str(Path(offline_seal.__file__).parents[1]), env.get("PYTHONPATH", "")]
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD, str(run)],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline() == "held\n"
        monkeypatch.setenv("OPENADAPT_SEALED_LOCK_DIR", str(places["cli", "locks"]))
        monkeypatch.setenv(at_rest.HOME_ENV, str(places["cli", "at-rest"]))
        monkeypatch.setenv("TMPDIR", str(places["cli", "tmp"]))
        monkeypatch.setenv("HOME", str(places["cli", "home"]))
        monkeypatch.setattr(tempfile, "tempdir", None)
        at_rest._reset_for_tests()
        refused = _in_thread(
            lambda: receipt_record.receipt_lock(run).__enter__(), timeout=1.5
        )
        assert refused == "blocked"  # the service's lock, though nothing is shared
        assert holder.stdin is not None
        holder.stdin.write("\n")
        holder.stdin.flush()
        assert holder.wait(20) == 0
        with receipt_record.receipt_lock(run):
            pass
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(10)
    lock = Path(os.path.realpath(run)).parent / f".{run.name}.receipt.lock"
    assert lock.is_file()  # beside the run, never one of its files
    assert not [name for name in os.listdir(run) if name.endswith(".lock")]


@_POSIX
@_NOT_ROOT
def test_a_run_lock_that_cant_be_made_is_run_lock_unreadable(home, tmp_path, encrypted):
    parent = tmp_path / "read-only"
    parent.mkdir()
    run = _encrypted_run(parent, "run")
    parent.chmod(0o555)  # the lock beside the run can't be made: EACCES
    try:
        with pytest.raises(LocalSealError) as refused:
            seal_run(run, home=home)
    finally:
        parent.chmod(0o700)
    assert refused.value.code == "run_lock_unreadable"
    assert not (run / SEAL_FILE).exists()


# 4. P1: a read-only parent never hides a live role lock.


@_POSIX
@_NOT_ROOT
@pytest.mark.parametrize("by_fd", [False, True])
def test_a_read_only_parent_never_hides_a_held_role_lock(tmp_path, by_fd):
    slot = tmp_path / "slot"
    slot.mkdir()
    fd = os.open(slot, os.O_RDONLY | os.O_DIRECTORY) if by_fd else None
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with keys._role_locks([(slot, fd)]) as locked:
            assert locked
            held.set()
            assert release.wait(30)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    entered: list[frozenset] = []
    try:
        assert held.wait(10)
        slot.chmod(0o555)  # no staging directory can be made beside the lock
        taker = threading.Thread(
            target=lambda: entered.append(keys._role_locks([(slot, fd)]).__enter__()),
            daemon=True,
        )
        taker.start()
        taker.join(1.0)
        assert entered == []  # waits for the holder; never enters unlocked
        release.set()
        holder.join(10)
        taker.join(20)
        # Released, its name unremovable in the read-only parent: no holder.
        assert entered == [frozenset()]
    finally:
        release.set()
        slot.chmod(0o700)
        if fd is not None:
            os.close(fd)


@_POSIX
@_NOT_ROOT
def test_a_read_only_parent_with_no_lock_is_read_only(tmp_path):
    slot = tmp_path / "slot"
    slot.mkdir()
    slot.chmod(0o555)
    try:
        with keys._role_locks([(slot, None)]) as locked:
            assert locked == frozenset()
    finally:
        slot.chmod(0o700)


@_POSIX
@_NOT_ROOT
def test_a_read_only_parent_with_an_unreadable_lock_is_never_read_only(
    tmp_path, monkeypatch
):
    slot = tmp_path / "slot"
    lock = slot / keys._ROLE_LOCK_NAME
    lock.mkdir(parents=True)
    (lock / f"{keys._OWNER_PREFIX}{os.getpid()}.feed").write_text("")
    lock.chmod(0o000)
    slot.chmod(0o555)
    monkeypatch.setattr(_key_lock, "_UNREADABLE_LOCK_WAIT_S", 0.3)
    try:
        with pytest.raises(OSError) as busy:
            with keys._role_locks([(slot, None)]):
                pass
        assert not isinstance(busy.value, keys.LockDirReadOnly)
    finally:
        slot.chmod(0o700)
        lock.chmod(0o700)


# 5. P1: a Seal retry records a verified seal.json its index doesn't name.


def test_a_seal_retry_indexes_an_unindexed_seal(home, tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    seal = seal_run(run, home=home)
    stored = (run / SEAL_FILE).read_bytes()
    # A Seal written before Seals were indexed, or one cut off before the
    # set's finalize: on disk, verified, but not in the authenticated index.
    writer = sealed_set.SealedSetWriter(run, "run", _key(), resume=True)
    writer.unlink(SEAL_FILE)
    writer.finalize()
    (run / SEAL_FILE).write_bytes(stored)
    assert SEAL_FILE not in sealed_set.open_set(run).indexed
    assert seal_run(run, home=home) == seal
    opened = sealed_set.open_set(run)
    assert SEAL_FILE in opened.indexed
    assert opened.read_bytes(SEAL_FILE) == stored
    assert seal_run(run, home=home) == seal  # and stays a plain retry


# 7. P2: no signer reads a report by a blocking open.


@_POSIX
def test_an_authorized_seal_never_blocks_on_a_report_fifo(tmp_path):
    from .test_run_authorization import _run
    from .test_run_authorization_sealing import _signed

    home, signer = _signed(tmp_path)
    run = _run(tmp_path, "r3")
    (run / "report.json").unlink()
    os.mkfifo(run / "report.json")
    from openadapt_flow.run_authorization import seal_authorized

    refused = _in_thread(
        lambda: seal_authorized(run, tmp_path / "auth", "r3", signer, home=home)
    )
    assert isinstance(refused, LocalSealError), refused
    assert refused.code == "report_unreadable"
    assert not (run / SEAL_FILE).exists()


@_POSIX
def test_the_post_sign_report_check_never_blocks_on_a_fifo(home, tmp_path, monkeypatch):
    from openadapt_types import receipt as r

    run = _plain_run(tmp_path)
    real_sign = r.sign_statement

    def sign_then_swap(*args, **kwargs):
        envelope = real_sign(*args, **kwargs)
        (run / "report.json").unlink()
        os.mkfifo(run / "report.json")  # put in place while signing
        return envelope

    monkeypatch.setattr(r, "sign_statement", sign_then_swap)
    refused = _in_thread(lambda: write_receipt_record(run, signer=_signer(), home=home))
    assert isinstance(refused, ReceiptRecordError), refused
    assert refused.code == "report_changed"
    assert not (run / receipt_record.RECEIPT_FILE).exists()


@_POSIX
def test_a_public_card_never_blocks_on_a_report_fifo(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    os.mkfifo(run / "report.json")
    assert _in_thread(lambda: receipt_record.public_reveal(run)) == ["flow_version"]


@_POSIX
def test_a_receipt_check_never_blocks_on_a_fifo(home, tmp_path):
    run = _plain_run(tmp_path)
    signer = _signer()
    write_receipt_record(run, signer=signer, home=home)
    from openadapt_types import receipt as r

    role = r.RoleKey(
        r.key_id(signer.public_raw()),
        base64.b64encode(signer.public_raw()).decode("ascii"),
        "this_computer",
    )
    (run / "report.json").unlink()
    os.mkfifo(run / "report.json")
    result = _in_thread(lambda: receipt_record.verify_run_receipt(run, [role]))
    assert result != "blocked"
    assert not getattr(result, "ok", True)


# 8. P2: dead-staging cleanup never follows a symlink.


@_POSIX
@pytest.mark.parametrize("by_fd", [False, True])
@pytest.mark.parametrize("target_kind", ["file", "directory"])
def test_dead_staging_cleanup_never_follows_a_link(tmp_path, by_fd, target_kind):
    lock_dir = tmp_path / "locks" / "x.lock"
    lock_dir.parent.mkdir()
    dead = f"{keys._OWNER_PREFIX}{_dead_pid()}.0badc0de"
    target = tmp_path / "victim"
    if target_kind == "file":
        target.write_text("secret")
        target.chmod(0o600)
    else:
        target.mkdir()
        (target / dead).write_text("kept")
        target.chmod(0o500)
    link = lock_dir.parent / f"{lock_dir.name}.{dead}{keys._STAGING_SUFFIX}"
    link.symlink_to(target)
    fd = os.open(lock_dir.parent, os.O_RDONLY | os.O_DIRECTORY) if by_fd else None
    try:
        keys._clear_dead_stagings(lock_dir, fd)
    finally:
        if fd is not None:
            os.close(fd)
    try:
        expected = 0o600 if target_kind == "file" else 0o500
        assert stat.S_IMODE(target.stat().st_mode) == expected
        if target_kind == "file":
            assert target.read_text() == "secret"
        else:
            assert (target / dead).read_text() == "kept"
        assert link.is_symlink()  # never ours: left as it is
    finally:
        target.chmod(0o700)
