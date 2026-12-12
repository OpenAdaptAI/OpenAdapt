"""Codex R50: a Seal on a finished encrypted run is recorded in its
authenticated index; every path to one run (``link/..`` included) reaches
one directory and one lock; that lock is the same whatever the process's
at-rest home; a report saved while a Seal is signed waits for it; a holder's
stale-lock directory is never empty at its name, and where it can't be held
open (Windows) it is pinned there while it is judged; a receipt file that
isn't a regular file is never overwritten; a FIFO at ``report.json`` never
blocks; a file Seal is never kept as the run's Seal; and without
``O_NOFOLLOW`` the regular-file reader still refuses a link."""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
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

from openadapt_flow import (  # noqa: E402
    _receipt_statement,
    offline_seal,
    receipt_record,
    sealed_set,
)
from openadapt_flow.execute import _key_files, _key_lock, keys  # noqa: E402
from openadapt_flow.offline_seal import (  # noqa: E402
    SEAL_FILE,
    LocalSealError,
    read_regular_file,
    seal_run,
    sign_file,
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
_WINDOWS = pytest.mark.skipif(sys.platform != "win32", reason="Windows handles")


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


# 1. P1: a Seal on a finished encrypted run is in its authenticated index.


def test_a_seal_on_a_finished_encrypted_run_is_indexed(home, tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "finished")
    header = (run / sealed_set.HEADER).read_bytes()
    seal = seal_run(run, home=home)
    assert (run / sealed_set.HEADER).read_bytes() != header
    opened = sealed_set.open_set(run)
    assert SEAL_FILE in opened.indexed
    assert opened.codec(SEAL_FILE) == "plain"  # readable without the key
    assert json.loads((run / SEAL_FILE).read_text()) == seal.wire()
    assert seal_run(run, home=home) == seal  # the retry reads it back

    (run / SEAL_FILE).unlink()  # a partial restore drops it
    with pytest.raises(ReceiptRecordError) as refused:
        write_receipt_record(run, home=home)
    assert refused.value.code == "existing_seal_unreadable"
    with pytest.raises(ReceiptRecordError) as other_key:
        write_receipt_record(run, signer=_signer(), home=home)
    assert other_key.value.code == "existing_seal_unreadable"
    assert not (run / receipt_record.RECEIPT_FILE).exists()


# 2. P1: ``link/..`` is resolved through the file system, for the lock and
# for the sealed set alike.


def _link_up(tmp_path: Path) -> tuple[Path, Path, Path]:
    """``base/link -> base/real/sub``: ``base/link/..`` is ``base/real``
    on disk, but ``base`` read lexically."""
    base = tmp_path / "base"
    (base / "real" / "sub").mkdir(parents=True)
    (base / "link").symlink_to(base / "real" / "sub", target_is_directory=True)
    return base, base / "real", base / "link" / ".."


@_POSIX
def test_a_link_and_dotdot_is_the_physical_directory(tmp_path):
    base, real, dotted = _link_up(tmp_path)
    assert os.path.samefile(dotted, real)
    identity = sealed_set._physical_identity
    assert identity(dotted) == identity(real)
    assert identity(dotted) != identity(base)
    assert identity(dotted / "run") == identity(real / "run")  # not made yet


@_POSIX
def test_a_link_and_dotdot_opens_one_run(home, tmp_path, encrypted):
    base, real, dotted = _link_up(tmp_path)
    physical = _encrypted_run(real, "run")
    # The run the name reads as lexically: another set, with another report.
    from openadapt_flow import crypto

    decoy = base / "run"
    with sealed_set.writing(decoy, "run", crypto.resolve_key(None)):
        sealed_set.write_bytes(decoy / "report.json", b'{"decoy": true}')
    via = dotted / "run"
    assert sealed_set.sealed_root(via / "report.json") == physical.resolve()
    raw = receipt_record.report_bytes_or_refuse(via)
    assert raw == receipt_record.report_bytes_or_refuse(physical)
    seal = seal_run(via, home=home)
    assert seal.subject_sha256 == hashlib.sha256(raw).hexdigest()
    assert (physical / SEAL_FILE).is_file()
    assert not (decoy / SEAL_FILE).exists()

    held, release, taken = threading.Event(), threading.Event(), threading.Event()

    def hold() -> None:
        with sealed_set.side_lock(physical, "receipt"):
            held.set()
            assert release.wait(20)

    def take() -> None:
        with sealed_set.side_lock(via, "receipt"):
            taken.set()

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert held.wait(10)
    taker = threading.Thread(target=take, daemon=True)
    taker.start()
    assert not taken.wait(1.0)  # one lock for both names
    release.set()
    holder.join(10)
    taker.join(10)
    assert taken.is_set()


# 3. P1: one run, one lock, whatever each process's at-rest home.

_HOLD = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from openadapt_flow import sealed_set

    with sealed_set.side_lock(Path(sys.argv[1]), "receipt"):
        print("held", flush=True)
        sys.stdin.readline()
    """
)


@_POSIX
def test_two_at_rest_homes_take_one_run_lock(home, tmp_path, encrypted, monkeypatch):
    from openadapt_flow import at_rest

    run = _encrypted_run(tmp_path, "shared")
    service_home = tmp_path / "service-home"
    env = {**os.environ, at_rest.HOME_ENV: str(service_home)}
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
        # This process: another at-rest home (the CLI's), the same run.
        monkeypatch.setenv(at_rest.HOME_ENV, str(tmp_path / "cli-home"))
        at_rest._reset_for_tests()
        taken = threading.Event()

        def take() -> None:
            with receipt_record.receipt_lock(run):
                taken.set()

        taker = threading.Thread(target=take, daemon=True)
        taker.start()
        assert not taken.wait(1.5)  # waits on the service's lock
        assert holder.stdin is not None
        holder.stdin.write("\n")
        holder.stdin.flush()
        assert holder.wait(20) == 0
        taker.join(15)
        assert taken.is_set()
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(10)
    for at_rest_home in (service_home, tmp_path / "cli-home"):
        assert not (at_rest_home / "locks").exists()


@_POSIX
@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes anywhere"
)
@pytest.mark.parametrize(
    "lock_dir,code", [("shared", "run_busy"), ("denied", "run_lock_unreadable")]
)
def test_an_unusable_lock_directory_is_a_local_seal_error(
    home, tmp_path, encrypted, monkeypatch, lock_dir, code
):
    run = _encrypted_run(tmp_path, "denied")
    if lock_dir == "shared":
        locks = tmp_path / "shared-locks"
        locks.mkdir()
        locks.chmod(0o777)  # another user could replace a lock in it
    else:
        parent = tmp_path / "read-only"
        parent.mkdir()
        locks = parent / "locks"
        parent.chmod(0o500)  # the lock directory can't be made: EACCES
    monkeypatch.setenv("OPENADAPT_SEALED_LOCK_DIR", str(locks))
    try:
        with pytest.raises(LocalSealError) as refused:
            seal_run(run, home=home)
    finally:
        (tmp_path / "read-only").exists() and (tmp_path / "read-only").chmod(0o700)
    assert refused.value.code == code
    assert not (run / SEAL_FILE).exists()


# 4. P1: a report saved while a Seal is being signed waits for it.


@pytest.mark.parametrize("kind", ["plain", "encrypted"])
def test_a_report_saved_while_sealing_waits(home, tmp_path, monkeypatch, kind):
    from openadapt_flow import at_rest
    from openadapt_flow.ir import RunReport

    if kind == "encrypted":
        _encrypted_env(tmp_path, monkeypatch)
        run = _encrypted_run(tmp_path, "run")
    else:
        run = _plain_run(tmp_path)
    try:
        raw = receipt_record.report_bytes_or_refuse(run)
        assert raw is not None
        saver: list[threading.Thread] = []
        signer = _signer()

        def factory() -> SoftwareSigner:
            # Called under the run's lock, once the report is read.
            thread = threading.Thread(
                target=lambda: RunReport(workflow_name="replayed", started_at="t").save(
                    run
                ),
                daemon=True,
            )
            thread.start()
            thread.join(0.5)
            assert thread.is_alive()  # the replay's save waits for the Seal
            assert receipt_record.report_bytes_or_refuse(run) == raw
            saver.append(thread)
            return signer

        seal = seal_run(run, home=home, signer_factory=factory)
        assert seal.subject_sha256 == hashlib.sha256(raw).hexdigest()
        saver[0].join(20)
        assert not saver[0].is_alive()
        saved = receipt_record.report_bytes_or_refuse(run)
        assert saved != raw and b"replayed" in (saved or b"")
        # The Seal published is over the report that was there; the new one
        # is a changed report, refused rather than re-signed.
        with pytest.raises(LocalSealError) as refused:
            seal_run(run, home=home, signer=signer)
        assert refused.value.code == "already_sealed"
    finally:
        at_rest._reset_for_tests()


def test_a_report_saved_while_a_receipt_is_signed_waits(home, tmp_path, monkeypatch):
    from openadapt_flow.ir import RunReport

    run = _plain_run(tmp_path)
    raw = (run / "report.json").read_bytes()
    real_build = receipt_record.build_statement
    saver: list[threading.Thread] = []

    def build_statement(*args, **kwargs):
        thread = threading.Thread(
            target=lambda: RunReport(workflow_name="r", started_at="t").save(run),
            daemon=True,
        )
        thread.start()
        thread.join(0.5)
        assert thread.is_alive()
        saver.append(thread)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(_receipt_statement, "build_statement", build_statement)
    envelope = write_receipt_record(run, signer=_signer(), home=home)
    from openadapt_types.receipt import report_subject_match

    statement = json.loads(base64.b64decode(envelope["payload"]).decode("utf-8"))
    assert report_subject_match(statement, file_bytes=raw) == "report.json"
    saver[0].join(20)
    assert (run / "report.json").read_bytes() != raw


# 5. P1: a holder's lock is never empty at its name, and without a
# descriptor (Windows) the lock judged is pinned at its name.


def _dead_owner_lock(lock_dir: Path) -> None:
    """A new-style lock whose holder died: its owner file, placeholders."""
    lock_dir.mkdir()
    (lock_dir / f"{keys._OWNER_PREFIX}{_dead_pid()}.dead").write_text("")
    for name in keys._PLACEHOLDERS:
        keys._Lock(lock_dir).make_placeholder(name)
    lock_dir.chmod(0o500)


@_POSIX
@pytest.mark.parametrize("by_fd", [False, True])
def test_a_new_holder_starting_before_the_rmdir_survives(tmp_path, monkeypatch, by_fd):
    lock_dir = tmp_path / ".key-role.lock"
    _dead_owner_lock(lock_dir)
    real_rmdir, real_mkdir = keys._Lock.rmdir, os.mkdir
    made, resume = threading.Event(), threading.Event()
    outcome: list[str | None] = []
    newcomer: list[threading.Thread] = []

    def mkdir(path, *a, **k):
        real_mkdir(path, *a, **k)
        if threading.current_thread() in newcomer and not made.is_set():
            made.set()  # its first directory made; paused before filling it
            assert resume.wait(20)

    def rmdir(self) -> None:
        if self.path == lock_dir and not newcomer:
            # Between the identity check and the rmdir by name: another
            # waiter clears the inspected lock and a new holder starts.
            lock_dir.rename(tmp_path / "inspected")
            thread = threading.Thread(
                target=lambda: outcome.append(keys._acquire_owned_dir(lock_dir)),
                daemon=True,
            )
            newcomer.append(thread)
            thread.start()
            assert made.wait(10)
        real_rmdir(self)

    monkeypatch.setattr(keys.os, "mkdir", mkdir)
    monkeypatch.setattr(keys._Lock, "rmdir", rmdir)
    parent_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY) if by_fd else None
    try:
        keys._break_stale_lock(lock_dir, dir_fd=parent_fd)
    finally:
        resume.set()
        if parent_fd is not None:
            os.close(parent_fd)
    newcomer[0].join(10)
    token = outcome[0]
    assert token is not None  # the new holder was never evicted
    assert token in os.listdir(lock_dir)
    keys._release_owned_dir(lock_dir, token)
    assert not lock_dir.exists()


@_POSIX
def test_a_lock_is_never_empty_at_its_name(tmp_path, monkeypatch):
    lock_dir = tmp_path / "x.lock"
    real_mkdir, real_noreplace = os.mkdir, keys._rename_noreplace
    seen: list[list[str]] = []

    def mkdir(path, *a, **k):
        assert Path(os.fspath(path)) != lock_dir, "made empty at the lock's name"
        return real_mkdir(path, *a, **k)

    def noreplace(src: Path, dst: Path) -> None:
        if dst == lock_dir:
            seen.append(sorted(os.listdir(src)))
        real_noreplace(src, dst)

    monkeypatch.setattr(keys.os, "mkdir", mkdir)
    monkeypatch.setattr(_key_lock, "_LOCK_AT", False)  # by path: renamed by path
    monkeypatch.setattr(_key_files, "_rename_noreplace", noreplace)
    token = keys._acquire_owned_dir(lock_dir)
    assert token is not None
    assert seen == [sorted([token, *keys._PLACEHOLDERS])]
    assert keys._acquire_owned_dir(lock_dir) is None  # held: no replace
    assert sorted(os.listdir(lock_dir)) == sorted([token, *keys._PLACEHOLDERS])
    assert [p.name for p in tmp_path.iterdir()] == [lock_dir.name]  # no staging
    keys._release_owned_dir(lock_dir, token)
    assert not lock_dir.exists()


@_POSIX
def test_a_dead_publishers_staging_is_cleared(tmp_path):
    lock_dir = tmp_path / "x.lock"
    dead = f"{keys._OWNER_PREFIX}{_dead_pid()}.0badc0de"
    stage = tmp_path / f"{lock_dir.name}.{dead}{keys._STAGING_SUFFIX}"
    stage.mkdir()
    (stage / dead).write_text("")
    live = f"{keys._OWNER_PREFIX}{os.getpid()}.feedface"
    filling = tmp_path / f"{lock_dir.name}.{live}{keys._STAGING_SUFFIX}"
    filling.mkdir()
    with keys._owned_dir_lock(lock_dir):
        assert not stage.exists()
        assert filling.is_dir()  # a live publisher's, still filling


class _WindowsShares:
    """Windows sharing, simulated: a pinned directory can't be renamed or
    removed by name until its handle closes; it is deleted through it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.pinned: dict[int, str] = {}
        self.deleted: list[str] = []
        self.unlinked_while_pinned: list[bool] = []
        real_open, real_close = keys._open_pinned_dir, keys._DirPin.close
        real_rename, real_rmdir, real_unlink = os.rename, os.rmdir, os.unlink
        shares = self

        def guard(path) -> None:
            if os.path.abspath(os.fspath(path)) in shares.pinned.values():
                raise PermissionError(errno.EACCES, "sharing violation", str(path))

        def open_pinned(path: Path) -> int:
            fd = real_open(path)
            shares.pinned[fd] = os.path.abspath(path)
            return fd

        def close(self) -> None:
            shares.pinned.pop(self._fd, None)
            real_close(self)

        def delete(fd: int) -> None:
            path = shares.pinned.pop(fd)
            shares.deleted.append(path)
            real_rmdir(path)

        def rename(src, dst, *a, **k):
            guard(src)
            guard(dst)
            return real_rename(src, dst, *a, **k)

        def rmdir(path, *a, **k):
            guard(path)
            return real_rmdir(path, *a, **k)

        def unlink(path, *a, **k):
            parent = os.path.dirname(os.path.abspath(os.fspath(path)))
            shares.unlinked_while_pinned.append(parent in shares.pinned.values())
            return real_unlink(path, *a, **k)

        monkeypatch.setattr(_key_lock, "_LOCK_AT", False)
        monkeypatch.setattr(_key_lock, "_PIN_DENIES_DELETE", True)
        monkeypatch.setattr(_key_lock, "_open_pinned_dir", open_pinned)
        monkeypatch.setattr(keys._DirPin, "close", close)
        monkeypatch.setattr(_key_lock, "_delete_by_handle", delete)
        monkeypatch.setattr(os, "rename", rename)
        monkeypatch.setattr(os, "rmdir", rmdir)
        monkeypatch.setattr(os, "unlink", unlink)


def _try_swap(lock_dir: Path, pid: str) -> bool:
    """Another waiter clears the lock, and a new legacy holder takes its
    name and writes its live ``pid``; False when the name can't be taken."""
    try:
        lock_dir.rename(lock_dir.with_name("inspected"))
    except PermissionError:
        return False
    lock_dir.mkdir()
    (lock_dir / "pid").write_text(pid, "ascii")
    return True


@_POSIX
@pytest.mark.parametrize("when", ["before_check", "before_unlink"])
def test_without_a_descriptor_a_pinned_lock_cant_be_swapped(
    tmp_path, monkeypatch, when
):
    shares = _WindowsShares(monkeypatch)
    lock_dir = tmp_path / ".key-role.lock"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text(str(_dead_pid()), "ascii")
    live = str(os.getpid())
    swapped: list[bool] = []
    real_check, real_is_file = keys._Lock.is_held_generation, keys._Lock.is_file_at

    def is_held_generation(self) -> bool:
        if when == "before_check" and not swapped:
            swapped.append(_try_swap(lock_dir, live))
        return real_check(self)

    looks: list[str] = []

    def is_file_at(self, name: str) -> bool:
        result = real_is_file(self, name)
        if sys._getframe(1).f_code.co_name == "_break_held_legacy_lock":
            looks.append(name)
        if when == "before_unlink" and looks.count("pid") == 2 and not swapped:
            # Read once, judged dead, the generation checked again: the
            # next step unlinks ``pid`` by name.
            assert self.pin is not None and real_check(self)
            swapped.append(_try_swap(lock_dir, live))
        return result

    monkeypatch.setattr(keys._Lock, "is_held_generation", is_held_generation)
    monkeypatch.setattr(keys._Lock, "is_file_at", is_file_at)
    keys._break_stale_lock(lock_dir)
    assert swapped == [False]  # the name could not be taken while pinned
    assert not lock_dir.exists()  # the dead holder's lock, and only it, cleared
    assert shares.deleted == [os.path.abspath(lock_dir)]  # through the handle
    assert shares.unlinked_while_pinned and all(shares.unlinked_while_pinned)


@_POSIX
def test_without_a_descriptor_a_lock_replaced_before_the_pin_is_kept(
    tmp_path, monkeypatch
):
    _WindowsShares(monkeypatch)
    lock_dir = tmp_path / ".key-role.lock"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text(str(_dead_pid()), "ascii")
    live = str(os.getpid())
    real_open = keys._open_pinned_dir

    def open_pinned(path: Path) -> int:
        assert _try_swap(lock_dir, live) is True  # before the name is pinned
        return real_open(path)

    monkeypatch.setattr(_key_lock, "_open_pinned_dir", open_pinned)
    keys._break_stale_lock(lock_dir)
    assert (lock_dir / "pid").read_text("ascii") == live


@_WINDOWS
def test_a_pinned_directory_cant_be_renamed_and_is_removed_by_handle(tmp_path):
    lock_dir = tmp_path / "x.lock"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text("1", "ascii")
    pin = keys._DirPin(lock_dir)
    try:
        with pytest.raises(PermissionError):
            os.rename(lock_dir, tmp_path / "moved")
        with pytest.raises(OSError):
            pin.remove()  # not empty
        (lock_dir / "pid").unlink()  # by name, inside the pinned directory
        pin.remove()
    finally:
        pin.close()
    assert not lock_dir.exists()


# 6. P2: a receipt file that isn't a regular file is never overwritten.


@_POSIX
@pytest.mark.parametrize("name", ["receipt.json", "receipt.private.json"])
@pytest.mark.parametrize("entry", ["fifo", "dangling", "link", "directory"])
def test_a_receipt_entry_that_isnt_a_file_is_never_replaced(
    home, tmp_path, name, entry
):
    run = _plain_run(tmp_path)
    path = run / name
    if entry == "fifo":
        os.mkfifo(path)
    elif entry == "dangling":
        path.symlink_to(tmp_path / "nowhere")
    elif entry == "link":
        (tmp_path / "elsewhere.json").write_text("{}")
        path.symlink_to(tmp_path / "elsewhere.json")
    else:
        path.mkdir()
    before = os.lstat(path)
    outcome = _in_thread(lambda: write_receipt_record(run, signer=_signer(), home=home))
    assert isinstance(outcome, ReceiptRecordError), outcome
    assert outcome.code == "existing_unreadable"
    after = os.lstat(path)
    assert (after.st_ino, after.st_mode) == (before.st_ino, before.st_mode)
    assert not (run / receipt_record.CARD_FILE).exists()


# 7. P2: a FIFO at report.json never blocks the receipt hook.


@_POSIX
def test_a_report_fifo_never_blocks(home, tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    os.mkfifo(run / "report.json")
    env = {"OPENADAPT_SEAL_HOME": str(home)}
    note = _in_thread(lambda: receipt_record.receipt_after_run(run, env))
    assert isinstance(note, str) and note.startswith("receipt not written"), note
    assert not (run / receipt_record.RECEIPT_FILE).exists()
    refused = _in_thread(lambda: seal_run(run, home=home))
    assert isinstance(refused, LocalSealError) and refused.code == "report_unreadable"
    assert _in_thread(lambda: receipt_record.report_is_synthetic(run)) is False
    with pytest.raises(offline_seal.ManifestUnreadable):
        receipt_record.report_bytes_or_refuse(run)


# 8. P2: a file Seal over the report is never kept as the run's Seal.


def test_a_file_seal_over_the_report_is_not_the_runs(home, tmp_path):
    signer = _signer()
    run = _plain_run(tmp_path)
    stored = sign_file(run / "report.json", home=home, signer=signer)
    assert stored.subject_kind == "file"
    assert (
        stored.subject_sha256
        == hashlib.sha256((run / "report.json").read_bytes()).hexdigest()
    )
    (run / SEAL_FILE).write_text(json.dumps(stored.wire(), indent=2, sort_keys=True))
    with pytest.raises(LocalSealError) as refused:
        seal_run(run, home=home, signer=signer)
    assert refused.value.code == "existing_seal_unreadable"
    with pytest.raises(ReceiptRecordError) as receipt:
        write_receipt_record(run, signer=signer, home=home)
    assert receipt.value.code == "sealed_elsewhere"


# 9. P2: without O_NOFOLLOW the regular-file reader still refuses a link.


def test_without_nofollow_a_link_to_a_file_is_refused(tmp_path, monkeypatch):
    target = tmp_path / "target.json"
    target.write_bytes(b"{}")
    link = tmp_path / "seal.json"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    with pytest.raises(OSError):
        read_regular_file(link)
    assert read_regular_file(target) == b"{}"


def test_without_nofollow_a_swap_after_the_look_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "receipt.json"
    path.write_bytes(b"first")
    other = tmp_path / "other.json"
    other.write_bytes(b"other")
    real_open = os.open

    def swapping_open(name, flags, *a, **k):
        if Path(os.fspath(name)) == path:
            os.replace(other, path)  # replaced between the look and the open
        return real_open(name, flags, *a, **k)

    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    monkeypatch.setattr(os, "open", swapping_open)
    with pytest.raises(OSError):
        read_regular_file(path)


def test_without_nofollow_a_reparse_point_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "report.json"
    path.write_bytes(b"{}")
    real = os.lstat(path)
    junction = types.SimpleNamespace(
        st_mode=real.st_mode, st_file_attributes=offline_seal._REPARSE_POINT
    )
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    monkeypatch.setattr(os, "lstat", lambda p, *a, **k: junction)
    with pytest.raises(OSError):
        read_regular_file(path)
