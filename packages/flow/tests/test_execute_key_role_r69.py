"""R69: a payload spare that is a second name of its file is removed, not
renamed over it (a rename between two names of one file does nothing); a
caller without the set's key never changes what an interrupted commit
left (the published header and its kept prior header stay as they are for
the opener that holds it); a header whose plain files were rolled back is
not a whole commit; and a Windows backup's descriptor is closed even when
it can't be stat'd."""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import sys
import textwrap
from contextlib import suppress
from pathlib import Path

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import at_rest, crypto, private_file, sealed_set  # noqa: E402

from .test_synthetic_receipts import _encrypted_env  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_OLD, _NEW = b'{"old": 1}', b'{"new": 2}'


@pytest.fixture()
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


# A pinned write of ``rel`` cut off right after the payload spare is linked
# ("payload_link") or right after the new header took its name
# ("after_rename").
_CUT = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from openadapt_flow import sealed_set

    run, rel, data, cut = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
    key = sys.argv[5] if len(sys.argv) > 5 else None
    real_link, real_replace = os.link, os.replace

    def link(src, dst, *a, **k):
        real_link(src, dst, *a, **k)
        name = os.fspath(dst)
        if (
            cut == "payload_link"
            and sealed_set._SPARE.fullmatch(name)
            and not sealed_set._HEADER_SPARE.fullmatch(name)
        ):
            os._exit(70)

    def replace(src, dst, *a, **k):
        real_replace(src, dst, *a, **k)
        if cut == "after_rename" and dst == sealed_set.HEADER and k.get("dst_dir_fd"):
            os._exit(67)

    os.link, os.replace = link, replace
    found = os.lstat(run)
    sealed_set.write_bytes(
        run / rel, data.encode(), key=key, root_identity=(found.st_dev, found.st_ino)
    )
    sys.exit(4)
    """
)


def _cut(run: Path, rel: str, data: bytes, cut: str, key: str | None = None) -> int:
    argv = [sys.executable, "-c", _CUT, str(run), rel, data.decode(), cut]
    return subprocess.run(
        argv + ([key] if key else []), env=dict(os.environ)
    ).returncode


def _unfinished_run(tmp_path: Path) -> tuple[Path, str]:
    run = tmp_path / "run"
    key = crypto.resolve_key(None)

    class _Stop(Exception):
        pass

    with suppress(_Stop), sealed_set.writing(run, "run", key):
        sealed_set.write_bytes(run / "report.json", _OLD)
        raise _Stop
    assert not isinstance(sealed_set.read_header(run).get("index"), str)
    return run, key


def _leftovers(root: Path) -> list[str]:
    return sorted(n for n in os.listdir(root) if n.endswith((".rollback", ".tmp")))


def _disk(root: Path) -> dict[str, bytes]:
    return {n: (root / n).read_bytes() for n in sorted(os.listdir(root))}


# 1. P1: a payload spare linked to its file, the commit cut off before the
# file was replaced, on an unfinished run.


@_POSIX
@pytest.mark.parametrize("first", ["open", "resume"])
def test_a_payload_spare_linked_to_its_file_is_removed(tmp_path, encrypted, first):
    run, key = _unfinished_run(tmp_path)
    assert _cut(run, "report.json", _NEW, "payload_link") == 70
    (spare,) = _leftovers(run)
    assert os.path.samestat(os.stat(run / spare), os.stat(run / "report.json.enc"))
    if first == "open":
        with pytest.raises(sealed_set.SealedSetError, match="never finalized"):
            sealed_set.SealedSet.open(run, key)
    else:
        writer = sealed_set.SealedSetWriter(run, "run", key, resume=True)
        assert {f: writer.read_bytes(f) for f in writer.files()} == {
            "report.json": _OLD
        }
    assert _leftovers(run) == []
    again = sealed_set.SealedSetWriter(run, "run", key, resume=True)
    assert {f: again.read_bytes(f) for f in again.files()} == {"report.json": _OLD}


def test_putting_back_a_second_name_of_the_same_file_removes_it(tmp_path):
    (tmp_path / "f").write_bytes(b"x")
    os.link(tmp_path / "f", tmp_path / "spare")
    sealed_set._put_back(os.fspath(tmp_path / "spare"), os.fspath(tmp_path / "f"))
    assert sorted(os.listdir(tmp_path)) == ["f"]
    (tmp_path / "spare").write_bytes(b"y")
    sealed_set._put_back(os.fspath(tmp_path / "spare"), os.fspath(tmp_path / "f"))
    assert _disk(tmp_path) == {"f": b"y"}


# 2. P1: an opener without the set's key leaves a published commit alone.


@_POSIX
def test_a_wrong_passphrase_leaves_a_published_commit(tmp_path, encrypted):
    run = tmp_path / "run"
    with sealed_set.writing(run, "run", "real-pass"):
        sealed_set.write_bytes(run / "report.json", b'{"v": 1}')
    assert sealed_set.read_header(run)["version"] == sealed_set.FORMAT_VERSION
    assert _cut(run, "report.json", b'{"v": 2}', "after_rename", "real-pass") == 67
    before = _disk(run)
    assert _leftovers(run)
    with pytest.raises((crypto.CryptoError, sealed_set.SealedSetError)):
        sealed_set.SealedSet.open(run, "wrong-pass")
    assert _disk(run) == before  # nothing changed
    opened = sealed_set.SealedSet.open(run, "real-pass")
    opened.verify_all()
    assert opened.read_bytes("report.json") == b'{"v": 2}'
    assert _leftovers(run) == []


@_POSIX
@pytest.mark.parametrize("opener", ["foreign_home", "keys_moved"])
def test_an_opener_without_the_device_key_leaves_a_published_commit(
    tmp_path, encrypted, monkeypatch, opener
):
    run, key = _unfinished_run(tmp_path)
    assert _cut(run, "report.json", _NEW, "after_rename") == 67
    before = _disk(run)
    assert _leftovers(run)
    home = os.environ[at_rest.HOME_ENV]
    keys, away = Path(home) / "keys", Path(home) / "keys.away"
    if opener == "foreign_home":
        monkeypatch.setenv(at_rest.HOME_ENV, str(tmp_path / "another-home"))
    else:
        keys.rename(away)
    at_rest._reset_for_tests()
    with pytest.raises((crypto.CryptoError, sealed_set.SealedSetError)):
        sealed_set.SealedSet.open(run)
    with pytest.raises((crypto.CryptoError, sealed_set.SealedSetError)):
        sealed_set.SealedSetWriter(run, "run", None, resume=True)
    assert _disk(run) == before
    monkeypatch.setenv(at_rest.HOME_ENV, home)
    if opener == "keys_moved":
        shutil.rmtree(keys, ignore_errors=True)  # any key made meanwhile
        away.rename(keys)
    at_rest._reset_for_tests()
    opened = sealed_set.SealedSet.open(run, key)
    opened.verify_all()
    assert opened.read_bytes("report.json") == _NEW
    assert _leftovers(run) == []


def test_a_key_error_is_never_taken_for_an_unpublished_commit(tmp_path, monkeypatch):
    def refuse(header, passphrase):  # type: ignore[no-untyped-def]
        raise sealed_set.SealedSetRestoreRequired("restore the recovery key")

    (tmp_path / sealed_set.HEADER).write_bytes(b"{}")
    monkeypatch.setattr(
        sealed_set,
        "parse_header_bytes",
        lambda raw: {"kind": "run", "index": "x"},
    )
    monkeypatch.setattr(sealed_set, "_derive", refuse)
    with pytest.raises(sealed_set.SealedSetRestoreRequired):
        sealed_set._committed_whole(tmp_path, None, lambda kind: None, None)


# 3. P1: a header whose plain file was rolled back is no whole commit.


def _kept_header_cut(
    monkeypatch: pytest.MonkeyPatch, root: Path, rel: str, data: bytes
) -> None:
    """A pinned commit of ``rel`` whose new header took its name but whose
    kept prior header can be neither removed nor put back: the file is
    rolled back, the new header and the prior one both left on disk."""
    real_unlink, real_replace = os.unlink, os.replace

    def unlink(path, *a, **k):  # type: ignore[no-untyped-def]
        if sealed_set._HEADER_SPARE.fullmatch(os.fspath(path)):
            raise OSError(errno.EACCES, "denied")
        return real_unlink(path, *a, **k)

    def replace(src, dst, *a, **k):  # type: ignore[no-untyped-def]
        if dst == sealed_set.HEADER and sealed_set._HEADER_SPARE.fullmatch(src):
            raise OSError(errno.ENOSPC, "full")
        return real_replace(src, dst, *a, **k)

    found = os.lstat(root)
    with monkeypatch.context() as patched:
        patched.setattr(os, "unlink", unlink)
        patched.setattr(os, "replace", replace)
        with pytest.raises(sealed_set.SealedSetError):
            sealed_set.write_bytes(
                root / rel, data, root_identity=(found.st_dev, found.st_ino)
            )
    assert any(sealed_set._HEADER_SPARE.fullmatch(n) for n in os.listdir(root))


def _sealed(tmp_path: Path, kind: str, files: dict[str, bytes]) -> Path:
    root = tmp_path / kind
    with sealed_set.writing(root, kind, crypto.resolve_key(None)):  # type: ignore[arg-type]
        for rel, data in files.items():
            sealed_set.write_bytes(root / rel, data)
    return root


def _read_all(root: Path) -> dict[str, bytes]:
    opened = sealed_set.SealedSet.open(root, crypto.resolve_key(None))
    opened.verify_all()
    return {f: opened.read_bytes(f) for f in opened.files()}


@_POSIX
@pytest.mark.parametrize(
    ("kind", "rel", "files"),
    [
        ("bundle", "manifest.json", {"workflow.json": b"{}", "manifest.json": b"1"}),
        ("bundle", "manifest.json", {"workflow.json": b"{}"}),
        ("run", "seal.json", {"report.json": _OLD, "seal.json": b"1"}),
        ("run", "receipt.json", {"report.json": _OLD, "receipt.json": b"1"}),
        ("run", "receipt.json", {"report.json": _OLD}),
    ],
)
def test_a_plain_file_rolled_back_under_a_kept_header_is_undone(
    tmp_path, encrypted, monkeypatch, kind, rel, files
):
    root = _sealed(tmp_path, kind, files)
    _kept_header_cut(monkeypatch, root, rel, b"2")
    if rel in files:
        assert (root / rel).read_bytes() == files[rel]  # rolled back
    else:
        assert not (root / rel).exists()  # never added
    assert _read_all(root) == files
    assert _leftovers(root) == []


@_POSIX
def test_a_runs_published_commit_stands_beside_a_changed_lease(tmp_path, encrypted):
    # A run's plain file the durable store rewrote since is no rollback.
    run = _sealed(
        tmp_path, "run", {"report.json": _OLD, ".attended_action.lease": b"a"}
    )
    assert _cut(run, "report.json", _NEW, "after_rename") == 67
    (run / ".attended_action.lease").write_bytes(b"b")
    assert _read_all(run) == {"report.json": _NEW, ".attended_action.lease": b"b"}
    assert _leftovers(run) == []


def test_a_runs_lock_file_may_change_beside_a_whole_commit(tmp_path):
    assert sealed_set._changes_outside_the_set("run", "checkpoints/a.lock", "plain")
    assert sealed_set._changes_outside_the_set("run", "x", "external")
    assert not sealed_set._changes_outside_the_set("run", "seal.json", "plain")
    assert not sealed_set._changes_outside_the_set("bundle", "manifest.json", "plain")


# 4. P2: a Windows backup's first descriptor is closed when it can't be
# stat'd.


def test_a_backup_descriptor_is_closed_when_it_cant_be_statd(tmp_path, monkeypatch):
    path = tmp_path / "report.pre-seal.json"
    path.write_bytes(b"{}")
    descriptor = os.open(path, os.O_RDONLY)
    closed: list[int] = []
    real_close = os.close

    def fstat(fd: int) -> os.stat_result:
        raise OSError(errno.EIO, "fstat failed")

    def close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(private_file.os, "fstat", fstat)
    monkeypatch.setattr(private_file.os, "close", close)
    with pytest.raises(OSError, match="fstat failed"):
        private_file.reopen_sharing_read_windows(
            descriptor, os.fspath(path), write=False
        )
    assert closed == [descriptor]
