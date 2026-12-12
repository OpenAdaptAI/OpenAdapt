"""Grok R68: a commit cut off on an unfinished run recovers on the first
open or resume, whichever comes first (a header whose index is whole
stands, any other commit is undone, and no spare is left either way); and
a Windows backup reopened sharing read alone must hold the bytes read
before it was closed."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from contextlib import suppress
from pathlib import Path

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import crypto, private_file, sealed_set  # noqa: E402

from .test_synthetic_receipts import _encrypted_env  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")
_OLD, _NEW = b'{"old": 1}', b'{"new": 2}'


@pytest.fixture()
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    from openadapt_flow import at_rest

    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


# 1. P1: a commit cut off on an unfinished version 3 run.

_CUT = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from openadapt_flow import sealed_set

    run, rel, cut = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    real_link, real_replace = os.link, os.replace

    def link(src, dst, *a, **k):
        if sealed_set._HEADER_SPARE.fullmatch(os.fspath(dst)):
            if cut == "before_link":
                os._exit(68)
            real_link(src, dst, *a, **k)
            if cut == "after_link":
                os._exit(69)
            return None
        return real_link(src, dst, *a, **k)

    def replace(src, dst, *a, **k):
        real_replace(src, dst, *a, **k)
        if cut == "after_rename" and dst == sealed_set.HEADER and k.get("dst_dir_fd"):
            os._exit(67)

    os.link, os.replace = link, replace
    found = os.lstat(run)
    sealed_set.write_bytes(
        run / rel, b'{"new": 2}', root_identity=(found.st_dev, found.st_ino)
    )
    sys.exit(4)
    """
)
_EXIT = {"before_link": 68, "after_link": 69, "after_rename": 67}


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


def _leftovers(run: Path) -> list[str]:
    return [n for n in os.listdir(run) if n.endswith((".rollback", ".tmp"))]


@_POSIX
@pytest.mark.parametrize("first", ["open", "resume"])
@pytest.mark.parametrize("rel", ["narration.json", "report.json"])
@pytest.mark.parametrize("cut", sorted(_EXIT))
def test_an_unfinished_runs_cut_commit_recovers_on_first_contact(
    tmp_path, encrypted, cut, rel, first
):
    run, key = _unfinished_run(tmp_path)
    done = subprocess.run(
        [sys.executable, "-c", _CUT, str(run), rel, cut], env=dict(os.environ)
    )
    assert done.returncode == _EXIT[cut]
    assert _leftovers(run)  # the commit's spare or marker, at least
    published = cut == "after_rename"  # the whole index is on disk
    expected = {"report.json": _OLD, rel: _NEW} if published else {"report.json": _OLD}
    if first == "open":
        if published:
            opened = sealed_set.SealedSet.open(run, key)
            opened.verify_all()
            assert {f: opened.read_bytes(f) for f in opened.files()} == expected
        else:
            # Recovered before the set is found unfinished, so it stays one
            # a durable resume can carry on.
            with pytest.raises(sealed_set.SealedSetError, match="never finalized"):
                sealed_set.SealedSet.open(run, key)
    else:
        writer = sealed_set.SealedSetWriter(run, "run", key, resume=True)
        assert {f: writer.read_bytes(f) for f in writer.files()} == expected
    assert _leftovers(run) == []
    again = sealed_set.SealedSetWriter(run, "run", key, resume=True)
    assert {f: again.read_bytes(f) for f in again.files()} == expected


def test_a_header_spare_is_never_a_payload_spare(tmp_path):
    spare = f".{sealed_set.HEADER}.0123456789ab.rollback"
    assert sealed_set._HEADER_SPARE.fullmatch(spare)
    # The payload recovery leaves it alone (it names no file of the set).
    (tmp_path / spare).write_bytes(b"{}")
    sealed_set._recover_leftovers(tmp_path, None, [spare])
    assert (tmp_path / spare).read_bytes() == b"{}"


# 2. P2: a Windows backup rewritten in place while it is reopened.


def _reopen(monkeypatch: pytest.MonkeyPatch, path: Path, rewrite: bytes | None) -> int:
    def reopened(name: str, *, write: bool) -> int:
        if rewrite is not None:
            with open(name, "r+b") as fh:  # the same file, new bytes
                fh.write(rewrite)
                fh.truncate()
        return private_file.open_binary(name, os.O_RDWR if write else os.O_RDONLY)

    monkeypatch.setattr(private_file, "open_existing_windows", reopened)
    first = private_file.open_binary(path, os.O_RDONLY)
    os.lseek(first, 5, os.SEEK_SET)
    return private_file.reopen_sharing_read_windows(first, os.fspath(path), write=False)


def test_a_backup_rewritten_while_reopened_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "report.pre-seal.json"
    path.write_bytes(b'{"execution_outcome":"VERIFIED","n":1}')
    with pytest.raises(private_file.PrivateFileError, match="rewritten"):
        _reopen(monkeypatch, path, b'{"execution_outcome":"VERIFIED","n":2}')


def test_a_backup_reopened_unchanged_is_held_from_its_start(tmp_path, monkeypatch):
    path = tmp_path / "report.pre-seal.json"
    data = b'{"execution_outcome":"VERIFIED","n":1}'
    path.write_bytes(data)
    descriptor = _reopen(monkeypatch, path, None)
    try:
        assert os.lseek(descriptor, 0, os.SEEK_CUR) == 0
        assert os.read(descriptor, 1 << 10) == data
    finally:
        os.close(descriptor)
