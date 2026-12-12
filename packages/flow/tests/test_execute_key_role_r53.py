"""Codex R53: a Windows junction (or any name-surrogate reparse point) above
a sealed set is followed like a symlink and refused inside one, and a set
rooted at the path's anchor (``/``, a drive, a UNC share) is found; a run
whose rejection committed but whose terminal report was never saved is
signed by neither a receipt nor a Seal; a Cloud attach makes its report
backup owner-only from its first byte; the receipt lock gives the physical
run it pinned and every caller reads and writes through it, so a retargeted
alias never redirects a hold to another run; redaction moves a receipt aside
with the Seal so the run can be sealed again; an attended rejection never
blocks on a FIFO report; the lock's reentry is by the run's identity, not
its spelling; and a plaintext run's lock is inside the run, so a read-only
parent never stops a report save."""

from __future__ import annotations

import contextlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import types
from pathlib import Path

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import (  # noqa: E402
    _receipt_run_dir,
    offline_seal,
    receipt_record,
    sealed_maintenance,
    sealed_set,
)

from .test_execute_key_role_r48 import REPORT, _plain_run  # noqa: E402
from .test_execute_key_role_r49 import _in_thread  # noqa: E402
from .test_execute_key_role_r52 import _HOLD  # noqa: E402
from .test_synthetic_receipts import _encrypted_env, _encrypted_run  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_FIFO = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs here")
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


def _junctions(monkeypatch: pytest.MonkeyPatch, links: dict[Path, Path]) -> None:
    """Make each directory in ``links`` look like a Windows junction to its
    target: ``os.path.isjunction`` says so (``S_ISLNK`` does not) and
    ``os.readlink`` names the target, as on Windows."""
    names = {os.fspath(k): os.fspath(v) for k, v in links.items()}
    real_readlink = os.readlink

    def isjunction(path: object) -> bool:
        return os.fspath(path) in names  # type: ignore[arg-type]

    def readlink(path: object, *args: object, **kwargs: object) -> str:
        found = names.get(os.fspath(path))  # type: ignore[arg-type]
        return found if found is not None else real_readlink(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os.path, "isjunction", isjunction, raising=False)
    monkeypatch.setattr(os, "readlink", readlink)


# 1. P1: junctions are links to the sealed-root walk; an anchor can be a root.


def test_a_junction_above_a_sealed_set_is_followed(tmp_path, encrypted, monkeypatch):
    real = _encrypted_run(tmp_path, "real")
    alias = tmp_path / "alias"
    alias.mkdir()  # a junction is a directory to everything but its tag
    _junctions(monkeypatch, {alias: real})
    assert sealed_set.sealed_root(alias / "report.json") == Path(os.path.realpath(real))
    _root, rel, _writer = sealed_set.resolve(alias / "report.json")
    assert rel == "report.json"
    # Reached through the junction, the report reads from its set, and a
    # write goes into it: never plaintext beside the junction.
    assert json.loads(sealed_set.read_bytes(alias / "report.json")) == REPORT
    sealed_set.write_bytes(alias / "note.json", b"{}")
    assert sealed_set.read_bytes(real / "note.json") == b"{}"
    assert list(alias.iterdir()) == []


def test_a_junction_inside_a_sealed_set_refuses(tmp_path, encrypted, monkeypatch):
    run = _encrypted_run(tmp_path, "run")
    outside = tmp_path / "outside"
    outside.mkdir()
    inner = run / "steps"
    inner.mkdir()
    _junctions(monkeypatch, {inner: outside})
    with pytest.raises(sealed_set.SealedSetError, match="link inside sealed set"):
        sealed_set.write_bytes(inner / "x.json", b"{}")
    assert list(outside.iterdir()) == []


def test_a_name_surrogate_reparse_tag_is_a_link():
    surrogate = types.SimpleNamespace(
        st_mode=stat.S_IFDIR | 0o755, st_reparse_tag=0xA0000003
    )
    plain = types.SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_reparse_tag=0)
    assert sealed_set._is_link("C:\\x", surrogate)  # type: ignore[arg-type]
    assert not sealed_set._is_link("C:\\absent-r53", plain)  # type: ignore[arg-type]


def test_a_set_rooted_at_the_anchor_is_found(tmp_path, monkeypatch):
    anchor = os.path.realpath(Path(tmp_path).anchor)
    writer = object()
    monkeypatch.setitem(sealed_set._WRITERS, anchor, writer)
    target = Path(anchor) / "r53-absent-anchor-dir" / "report.json"
    root, rel, found = sealed_set.resolve(target)
    assert root == Path(anchor)
    assert rel == "r53-absent-anchor-dir/report.json"
    assert found is writer


# 2. P1: a rejection that committed without its terminal report is unsigned.


def _paused_run(tmp_path: Path) -> tuple[Path, object]:
    from openadapt_flow.ir import RunReport
    from openadapt_flow.runtime.durable.checkpoint import (
        CheckpointStore,
        PendingEscalation,
    )

    run = tmp_path / "run"
    report = RunReport.model_validate(REPORT)
    report.save(run)
    pending = PendingEscalation(
        workflow_name="w",
        step_index=1,
        step_id="s2",
        category="effect_escalated",
        proposed_options=["Abort the run"],
    )
    CheckpointStore(run).write_pending(pending)
    return run, pending


@pytest.mark.parametrize("interruption", ["save_failed", "crashed"])
def test_an_unpublished_rejection_is_never_signed(
    tmp_path, home, monkeypatch, interruption
):
    from openadapt_flow.ir import RunReport
    from openadapt_flow.runtime.durable import attended
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    run, pending = _paused_run(tmp_path)
    before = (run / "report.json").read_bytes()
    store = CheckpointStore(run)
    if interruption == "save_failed":

        def fail(*_args: object, **_kwargs: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(RunReport, "save", fail)
        with pytest.raises(OSError, match="disk full"):
            attended._terminate_rejected_run(run, store, pending)  # type: ignore[arg-type]
        monkeypatch.undo()
    else:
        # The process dies right after the pause commits status="rejected".
        store.cas_pending(
            store.model_digest(pending),  # type: ignore[arg-type]
            pending.model_copy(update={"status": "rejected"}),  # type: ignore[attr-defined]
        )
    assert store.read_pending().status == "rejected"  # type: ignore[union-attr]
    assert (run / "report.json").read_bytes() == before  # the old report
    with pytest.raises(receipt_record.ReceiptRecordError) as receipt:
        receipt_record.write_receipt_record(run, home=home)
    assert receipt.value.code == "rejection_unpublished"
    with pytest.raises(offline_seal.LocalSealError) as seal:
        offline_seal.seal_run(run, home=home)
    assert seal.value.code == "rejection_unpublished"
    assert not (run / "receipt.json").exists()
    assert not (run / "seal.json").exists()


def test_a_published_rejection_is_signed(tmp_path, home):
    from openadapt_flow.runtime.durable import attended
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    run, pending = _paused_run(tmp_path)
    attended._terminate_rejected_run(run, CheckpointStore(run), pending)  # type: ignore[arg-type]
    assert json.loads((run / "report.json").read_text())["canceled"] is True
    receipt_record.write_receipt_record(run, home=home)
    offline_seal.seal_run(run, home=home)
    assert (run / "receipt.json").is_file() and (run / "seal.json").is_file()


# 3. P1: a Cloud attach's report backup is owner-only from its first byte.


@_POSIX
def test_the_cloud_attach_backup_is_owner_only(tmp_path):
    from openadapt_flow import cloud_seal

    run = tmp_path / "run"
    run.mkdir()
    report = run / "report.json"
    original = json.dumps({"execution_outcome": "VERIFIED"}).encode()
    report.write_bytes(original)
    os.chmod(report, 0o600)
    previous = os.umask(0o022)
    try:
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    finally:
        os.umask(previous)
    backup = run / "report.pre-seal.json"
    assert backup.read_bytes() == original
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    # A second attach keeps the first backup, never rewrites it.
    cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert backup.read_bytes() == original


@_POSIX
def test_the_cloud_attach_backup_never_writes_through_a_link(tmp_path):
    from openadapt_flow import cloud_seal

    run = tmp_path / "run"
    run.mkdir()
    (run / "report.json").write_text(json.dumps({"execution_outcome": "VERIFIED"}))
    elsewhere = tmp_path / "elsewhere.json"
    (run / "report.pre-seal.json").symlink_to(elsewhere)
    # R58: a link there refuses (never followed, never replaced).
    with pytest.raises(cloud_seal.CloudSealError, match="backup_unreadable"):
        cloud_seal.attach_receipt(run, {"execution_id": "e1"}, "e1")
    assert not elsewhere.exists()


# 4. P1: every receipt_lock caller works on the run the lock pinned.


def _retarget_on_lock(monkeypatch, alias: Path, second: Path) -> None:
    """Retarget ``alias`` at ``second`` the moment the lock is taken."""
    original = receipt_record._take_receipt_lock

    @contextlib.contextmanager
    def take(run: Path, sealed: bool, *rest):  # type: ignore[no-untyped-def]
        with original(run, sealed, *rest):
            alias.unlink()
            alias.symlink_to(second, target_is_directory=True)
            yield

    monkeypatch.setattr(_receipt_run_dir, "_take_receipt_lock", take)


def _two_runs(tmp_path: Path, report: dict) -> tuple[Path, Path, Path]:
    first, second = tmp_path / "first", tmp_path / "second"
    for run in (first, second):
        run.mkdir()
        (run / "report.json").write_text(json.dumps(report, indent=2))
    alias = tmp_path / "alias"
    alias.symlink_to(first, target_is_directory=True)
    return first, second, alias


@_POSIX
def test_the_lock_gives_the_run_it_pinned(tmp_path, monkeypatch):
    first, second, alias = _two_runs(tmp_path, REPORT)
    _retarget_on_lock(monkeypatch, alias, second)
    with receipt_record.receipt_lock(alias) as pinned:
        assert pinned == Path(os.path.realpath(first))
        # The alias now names the other run; the hold is still the first's.
        assert (pinned / "report.json").read_bytes() == (
            first / "report.json"
        ).read_bytes()
        with receipt_record.receipt_lock(first / ".." / "first") as inner:
            assert inner == pinned  # reentry: the same run, another name


@_POSIX
@pytest.mark.parametrize(
    "operation", ["redact", "seal", "receipt", "attach", "save", "promote"]
)
def test_a_retargeted_alias_never_redirects_a_hold(
    tmp_path, home, monkeypatch, operation
):
    from openadapt_flow import cloud_seal
    from openadapt_flow.ir import RunReport
    from openadapt_flow.report_redaction import redact_run

    token = "ghp_" + "a1B2c3D4e5" * 4
    report = {**REPORT, "note": f"Authorization: Bearer {token}"}
    first, second, alias = _two_runs(tmp_path, report)
    untouched = sorted(os.listdir(second)), (second / "report.json").read_bytes()
    candidate = alias / ".report.terminal-candidate.json"
    if operation == "promote":
        RunReport.model_validate(REPORT).save(alias, filename=candidate.name)
    _retarget_on_lock(monkeypatch, alias, second)
    if operation == "redact":
        assert redact_run(alias).changed
        assert token not in (first / "report.json").read_text()
    elif operation == "seal":
        offline_seal.seal_run(alias, home=home, allow_unredacted=True)
        assert (first / "seal.json").is_file()
    elif operation == "receipt":
        receipt_record.write_receipt_record(alias, home=home)
        assert (first / "receipt.json").is_file()
    elif operation == "attach":
        cloud_seal.attach_receipt(alias, {"execution_id": "e1"}, "e1")
        assert json.loads((first / "report.json").read_text())["cloud_execution_id"]
    elif operation == "save":
        RunReport.model_validate({**REPORT, "workflow_name": "saved"}).save(alias)
        saved = json.loads((first / "report.json").read_text())
        assert saved["workflow_name"] == "saved"
    else:
        receipt_record.promote_report(alias, candidate)
        assert not (first / candidate.name).exists()
    assert (sorted(os.listdir(second)), (second / "report.json").read_bytes()) == (
        untouched
    )


# 5. P2: redaction moves a receipt aside with the Seal; the run reseals.


def test_a_redacted_receipted_run_seals_again(tmp_path, home):
    from openadapt_flow.report_redaction import redact_run

    token = "ghp_" + "a1B2c3D4e5" * 4
    run = tmp_path / "run"
    run.mkdir()
    (run / "report.json").write_text(
        json.dumps({**REPORT, "note": f"Authorization: Bearer {token}"}, indent=2)
    )
    offline_seal.seal_run(run, home=home, allow_unredacted=True)
    receipt_record.write_receipt_record(run, home=home)
    assert (run / "receipt.json").is_file() and (run / "seal.json").is_file()
    redaction = redact_run(run)
    assert redaction.changed and redaction.kept is not None
    moved = set(redaction.moved_seals)
    # R54: the receipt's public card moves aside with it.
    assert moved == {
        "seal.json",
        "receipt.json",
        "receipt.private.json",
        "receipt.card.json",
    }
    for name in moved:
        assert not (run / name).exists() and (redaction.kept / name).is_file()
    resealed = offline_seal.seal_run(run, home=home)
    receipt_record.write_receipt_record(run, home=home)
    import hashlib

    digest = hashlib.sha256((run / "report.json").read_bytes()).hexdigest()
    assert resealed.subject_sha256 == digest
    assert token not in (run / "receipt.json").read_text()


# 6. P2: an attended rejection never blocks on a FIFO report.


@_FIFO
def test_an_attended_rejection_never_blocks_on_a_fifo_report(tmp_path):
    from openadapt_flow.runtime.durable import attended

    run = tmp_path / "run"
    run.mkdir()
    os.mkfifo(run / "report.json")
    committed: list[object] = []
    checkpoints = types.SimpleNamespace(
        cas_pending=lambda *args: committed.append(args),
        model_digest=lambda pending: "digest",
    )
    checkpoints.bound_to = lambda _run: checkpoints
    pending = types.SimpleNamespace(model_copy=lambda update: update)
    outcome = _in_thread(
        lambda: attended._terminate_rejected_run(run, checkpoints, pending),  # type: ignore[arg-type]
        5,
    )
    assert outcome is None  # unreadable report: the rejection still stands
    assert committed
    # The lock was released: another holder takes it at once.
    assert _in_thread(lambda: receipt_record.receipt_lock(run).__enter__(), 5) == (
        Path(os.path.realpath(run))
    )


@_FIFO
def test_a_plaintext_sealed_set_read_never_blocks_on_a_fifo(tmp_path):
    os.mkfifo(tmp_path / "report.json")
    for read in (sealed_set.read_bytes, sealed_set.read_text):
        assert isinstance(
            _in_thread(lambda: read(tmp_path / "report.json"), 5), OSError
        )


# 7. P2: reentry is by the run's identity, whatever its spelling.


def test_reentry_by_another_case_of_the_run(tmp_path):
    run = tmp_path / "Run"
    run.mkdir()
    lower = tmp_path / "run"
    if not lower.exists() or not os.path.samefile(run, lower):
        pytest.skip("needs a case-insensitive file system")

    def nested() -> str:
        with receipt_record.receipt_lock(run) as outer:
            with receipt_record.receipt_lock(lower) as inner:
                assert inner == outer
                return "ok"

    assert _in_thread(nested, timeout=15) == "ok"


def test_reentry_keys_on_device_and_inode(tmp_path):
    run = _plain_run(tmp_path)
    found = os.stat(run)
    assert receipt_record._run_identity(run) == (found.st_dev, found.st_ino)
    absent = tmp_path / "Absent"
    assert receipt_record._run_identity(absent) == os.path.normcase(str(absent))


# 8. P2: a plaintext run's lock is inside it; a read-only parent is fine.


@pytest.fixture()
def read_only_parent(tmp_path: Path):
    parent = tmp_path / "parent"
    run = parent / "run"
    run.mkdir(parents=True)
    os.chmod(parent, 0o555)
    try:
        yield run
    finally:
        os.chmod(parent, 0o755)


@_POSIX
@_NOT_ROOT
def test_a_report_saves_under_a_read_only_parent(read_only_parent):
    from openadapt_flow.ir import RunReport

    run = read_only_parent
    RunReport.model_validate(REPORT).save(run)
    saved = json.loads((run / "report.json").read_text())
    assert saved["workflow_name"] == REPORT["workflow_name"]
    assert (run / receipt_record.LOCK_FILE).is_file()
    assert sorted(os.listdir(run.parent)) == ["run"]  # nothing beside the run


@_POSIX
@_NOT_ROOT
def test_a_read_only_parent_run_seals_and_verifies(read_only_parent, home):
    from openadapt_flow.ir import RunReport

    run = read_only_parent
    RunReport.model_validate(REPORT).save(run)
    receipt_record.write_receipt_record(run, home=home)
    offline_seal.seal_run(run, home=home)
    from openadapt_types.seal import parse_key_registry

    from openadapt_flow.offline_seal import public_key_entry

    registry = parse_key_registry([public_key_entry(home)])
    assert offline_seal.verify_run(run, registry).ok


@_POSIX
@_NOT_ROOT
@pytest.mark.parametrize("directory_lock", ["posix", "windows"])
def test_two_environments_share_the_in_run_lock(
    read_only_parent, tmp_path, monkeypatch, directory_lock
):
    run = read_only_parent
    (run / "report.json").write_text(json.dumps(REPORT))
    places = {}
    for side in ("service", "cli"):
        for what in ("locks", "tmp", "home"):
            places[side, what] = tmp_path / side / what
            if what != "locks":
                places[side, what].mkdir(parents=True)
    env = {
        **os.environ,
        "OPENADAPT_SEALED_LOCK_DIR": str(places["service", "locks"]),
        "TMPDIR": str(places["service", "tmp"]),
        "HOME": str(places["service", "home"]),
    }
    env["PYTHONPATH"] = os.pathsep.join(
        [str(Path(offline_seal.__file__).parents[1]), env.get("PYTHONPATH", "")]
    )
    if directory_lock == "windows":
        monkeypatch.setattr(
            sealed_maintenance,
            "_root_directory_lock",
            lambda root, deadline: contextlib.nullcontext(),
        )
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD, str(run), directory_lock],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline() == "held\n"
        monkeypatch.setenv("OPENADAPT_SEALED_LOCK_DIR", str(places["cli", "locks"]))
        monkeypatch.setenv("TMPDIR", str(places["cli", "tmp"]))
        monkeypatch.setenv("HOME", str(places["cli", "home"]))
        monkeypatch.setattr(tempfile, "tempdir", None)
        blocked = _in_thread(
            lambda: receipt_record.receipt_lock(run).__enter__(), timeout=1.5
        )
        assert blocked == "blocked"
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
    assert (run / receipt_record.LOCK_FILE).is_file()
    assert sorted(os.listdir(run.parent)) == ["run"]


def test_an_encrypted_run_keeps_its_lock_outside_the_set(tmp_path, encrypted):
    run = _encrypted_run(tmp_path, "run")
    with receipt_record.receipt_lock(run):
        pass
    assert not (run / receipt_record.LOCK_FILE).exists()
    assert receipt_record.LOCK_FILE not in sealed_set.open_set(run).files("")
    assert (tmp_path / ".run.receipt.lock").is_file()
