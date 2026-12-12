"""R70: a plain file of a set (a receipt, a manifest) rolled back under a
kept header counts against the commit on a finished and an unfinished set
alike, and only the files the durable store writes in place (its claim,
capability secret, lease, lock files) may change beside a whole commit; a
version 3 header's spare is opened through its own recipients, never
asking for a passphrase that would read a corrupt header on disk; and on a
Windows without pywin32 the Win32 file checks go through ``kernel32``."""

from __future__ import annotations

import ctypes
import errno
import os
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("openadapt_types.execute")

from openadapt_flow import (  # noqa: E402
    at_rest,
    crypto,
    private_file,
    sealed_set,
    win32_files,
)

from .test_execute_key_role_r69 import (  # noqa: E402
    _NEW,
    _OLD,
    _cut,
    _kept_header_cut,
    _leftovers,
    _read_all,
    _sealed,
)
from .test_synthetic_receipts import _encrypted_env  # noqa: E402

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")


@pytest.fixture()
def encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


def _unfinished(tmp_path: Path, files: dict[str, bytes]) -> Path:
    run = tmp_path / "run"

    class _Stop(Exception):
        pass

    with suppress(_Stop), sealed_set.writing(run, "run", crypto.resolve_key(None)):
        for rel, data in files.items():
            sealed_set.write_bytes(run / rel, data)
        raise _Stop
    assert not isinstance(sealed_set.read_header(run).get("index"), str)
    return run


# 1. P1: a plain file rolled back under a kept header is no whole commit,
# finished set or not.


@_POSIX
@pytest.mark.parametrize(
    "files",
    [{"report.json": _OLD}, {"report.json": _OLD, "seal.json": b"1"}],
    ids=["seal_added", "seal_changed"],
)
def test_an_unfinished_runs_rolled_back_receipt_never_finalizes_it(
    tmp_path, encrypted, monkeypatch, files
):
    run = _unfinished(tmp_path, files)
    header = sealed_set.read_header(run)
    _kept_header_cut(monkeypatch, run, "seal.json", b"2")
    if "seal.json" in files:
        assert (run / "seal.json").read_bytes() == b"1"  # rolled back
    else:
        assert not (run / "seal.json").exists()  # never added
    with pytest.raises(sealed_set.SealedSetError, match="never finalized"):
        sealed_set.SealedSet.open(run, crypto.resolve_key(None))
    assert sealed_set.read_header(run) == header  # the kept header is back
    assert _leftovers(run) == []


@_POSIX
def test_a_finished_runs_adopted_receipt_rolled_back_restores_the_header(
    tmp_path, encrypted, monkeypatch
):
    run = _sealed(tmp_path, "run", {"report.json": _OLD})
    (run / "seal.json").write_bytes(b"1")  # beside the index, not in it
    header = sealed_set.read_header(run)
    _kept_header_cut(monkeypatch, run, "seal.json", b"2")
    assert (run / "seal.json").read_bytes() == b"1"  # rolled back
    opened = sealed_set.SealedSet.open(run, crypto.resolve_key(None))
    assert sealed_set.read_header(run) == header
    assert opened.read_bytes("report.json") == _OLD
    assert opened.read_bytes("seal.json") == b"1"
    assert _leftovers(run) == []


@_POSIX
def test_a_published_commit_stands_beside_a_changed_lease(tmp_path, encrypted):
    run = _sealed(
        tmp_path, "run", {"report.json": _OLD, ".attended_action.lease": b"a"}
    )
    assert _cut(run, "report.json", _NEW, "after_rename") == 67
    (run / ".attended_action.lease").write_bytes(b"b")
    assert _read_all(run) == {"report.json": _NEW, ".attended_action.lease": b"b"}
    assert _leftovers(run) == []


def test_only_the_durable_stores_files_change_outside_the_set():
    for rel in (
        ".durable_run.claim",
        ".attended_capability.key",
        ".attended_action.lease",
        ".durable_state.lock",
        "checkpoints/a.lock",
    ):
        assert sealed_set._changes_outside_the_set("run", rel, "plain")
    assert sealed_set._changes_outside_the_set("bundle", "x", "external")
    for rel in ("seal.json", "receipt.json", "item-approval/approver-root.json"):
        assert not sealed_set._changes_outside_the_set("run", rel, "plain")
    assert not sealed_set._changes_outside_the_set("bundle", "manifest.json", "plain")
    assert not sealed_set._changes_outside_the_set(
        "bundle", ".attended_action.lease", "plain"
    )


# 2. P2: a version 3 header's spare opens with no passphrase while the
# header on disk is corrupt.


@_POSIX
def test_a_v3_spare_recovers_a_corrupt_header_without_a_passphrase(
    tmp_path, encrypted, monkeypatch
):
    run = _sealed(tmp_path, "run", {"report.json": _OLD})
    assert sealed_set.read_header(run)["version"] == sealed_set.ENVELOPE_VERSION
    (Path(os.environ[at_rest.HOME_ENV]) / "keys" / at_rest.KEY_NAME).unlink(
        missing_ok=True
    )
    monkeypatch.setenv(at_rest.ENCRYPT_ENV, "0")
    at_rest._reset_for_tests()
    good = (run / sealed_set.HEADER).read_bytes()
    (run / f".{sealed_set.HEADER}.112233445566.rollback").write_bytes(good)
    (run / sealed_set.HEADER).write_bytes(b"{corrupt truncated")
    opened = sealed_set.SealedSet.open(run)
    opened.verify_all()
    assert opened.read_bytes("report.json") == _OLD
    assert (run / sealed_set.HEADER).read_bytes() == good
    assert _leftovers(run) == []


def test_a_v3_header_key_never_asks_for_a_passphrase(monkeypatch):
    def ask(kind: str) -> None:
        raise AssertionError("asked for a passphrase")

    seen: list[object] = []
    monkeypatch.setattr(
        sealed_set, "_derive", lambda header, passphrase: seen.append(passphrase)
    )
    v3 = {"kind": "run", "version": sealed_set.ENVELOPE_VERSION}
    sealed_set._header_key(v3, ask)
    sealed_set._header_key({"kind": "run", "version": 1}, lambda kind: "p")
    assert seen == [None, "p"]


# 3. Windows without pywin32: the same calls through kernel32.


class _Kernel32:
    """``kernel32`` with one file: ``attributes`` and ``links`` as its
    handle reports them, or ``fail`` (a Win32 error) for ``CreateFileW``."""

    def __init__(self, *, attributes: int = 0x80, links: int = 1, fail: int = 0):
        self.attributes, self.links, self.fail = attributes, links, fail
        self.opened: list[tuple[Any, ...]] = []
        self.closed: list[int] = []
        self.error = 0

    def CreateFileW(self, *args: Any) -> int | None:  # noqa: N802
        self.opened.append(args)
        if self.fail:
            self.error = self.fail
            return ctypes.c_void_p(-1).value
        return 77

    def GetFileInformationByHandle(self, handle: int, ref: Any) -> int:  # noqa: N802
        assert handle == 77
        info = ref._obj
        info.dwFileAttributes, info.nNumberOfLinks = self.attributes, self.links
        return 1

    def CloseHandle(self, handle: int) -> int:  # noqa: N802
        self.closed.append(handle)
        return 1


def _fallback(
    monkeypatch: pytest.MonkeyPatch, kernel32: _Kernel32
) -> list[tuple[int, int]]:
    """Make ``private_file`` take ``kernel32`` as on a Windows without
    pywin32, ``msvcrt`` handing back the handle as its descriptor."""
    for name in ("pywintypes", "win32con", "win32file"):
        monkeypatch.setitem(sys.modules, name, None)  # import fails
    monkeypatch.setattr(private_file, "_windows", lambda: True)
    monkeypatch.setattr(
        win32_files,
        "kernel32_modules",
        lambda: win32_files.modules(kernel32, lambda: kernel32.error),
    )
    handed: list[tuple[int, int]] = []

    class _Msvcrt:
        @staticmethod
        def open_osfhandle(handle: int, flags: int) -> int:
            handed.append((handle, flags))
            return handle

        @staticmethod
        def get_osfhandle(descriptor: int) -> int:
            return descriptor

    monkeypatch.setitem(sys.modules, "msvcrt", _Msvcrt)
    monkeypatch.setattr(private_file, "_require_owner_only", lambda fd, path: None)
    return handed


def test_without_pywin32_or_windows_the_checks_refuse(monkeypatch):
    for name in ("pywintypes", "win32con", "win32file"):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setattr(private_file, "_windows", lambda: False)
    with pytest.raises(private_file.PrivateFileError, match="Windows runtime"):
        private_file._win32()
    monkeypatch.setattr(private_file, "_windows", lambda: True)
    monkeypatch.setattr(
        win32_files, "kernel32_modules", lambda: getattr(ctypes, "no_windll")
    )
    with pytest.raises(private_file.PrivateFileError, match="Windows runtime"):
        private_file._win32()


def test_pywin32_is_used_when_it_imports(monkeypatch):
    found = [object(), object(), object()]
    for name, module in zip(("pywintypes", "win32con", "win32file"), found):
        monkeypatch.setitem(sys.modules, name, module)
    assert list(private_file._win32()) == found


@pytest.mark.parametrize("extra_links", [False, True])
def test_kernel32_opens_an_existing_file_as_pywin32_does(monkeypatch, extra_links):
    kernel32 = _Kernel32()
    handed = _fallback(monkeypatch, kernel32)
    descriptor = private_file.open_existing_windows(
        "C:/run/report.json", write=True, allow_extra_links=extra_links
    )
    assert descriptor == 77
    ((path, access, share, security, disposition, flags, template),) = kernel32.opened
    assert (path, security, template) == ("C:/run/report.json", None, None)
    assert access == win32_files.GENERIC_READ | win32_files.GENERIC_WRITE
    assert share == win32_files.FILE_SHARE_READ | (
        win32_files.FILE_SHARE_DELETE if extra_links else 0
    )
    assert disposition == win32_files.OPEN_EXISTING
    assert flags == (
        win32_files.FILE_ATTRIBUTE_NORMAL | win32_files.FILE_FLAG_OPEN_REPARSE_POINT
    )
    assert handed and handed[0][0] == 77  # detached, so never closed here
    assert kernel32.closed == []
    private_file.require_sole_name_windows(77, "C:/run/report.json")


@pytest.mark.parametrize(
    "found", [{"attributes": 0x400}, {"links": 2}], ids=["reparse", "links"]
)
def test_kernel32_refuses_a_link_and_closes_it(monkeypatch, found):
    kernel32 = _Kernel32(**found)
    handed = _fallback(monkeypatch, kernel32)
    with pytest.raises(private_file.PrivateFileError, match="a link"):
        private_file.open_existing_windows("C:/run/report.json", write=False)
    assert kernel32.closed == [77] and handed == []


def test_kernel32_refuses_a_second_name_by_handle(monkeypatch):
    _fallback(monkeypatch, _Kernel32(links=2))
    with pytest.raises(private_file.PrivateFileError, match="not its only name"):
        private_file.require_sole_name_windows(77, "C:/run/report.json")


@pytest.mark.parametrize(
    ("code", "raised"),
    [(2, FileNotFoundError), (3, FileNotFoundError), (5, PermissionError)],
)
def test_kernel32_errors_map_as_pywin32s_do(monkeypatch, code, raised):
    _fallback(monkeypatch, _Kernel32(fail=code))
    with pytest.raises(raised) as caught:
        private_file.open_existing_windows("C:/run/report.json", write=False)
    assert caught.value.errno == (errno.EACCES if code == 5 else errno.ENOENT)


def test_kernel32_pins_a_directory_and_closes_it(monkeypatch):
    kernel32 = _Kernel32(attributes=0x10)
    _fallback(monkeypatch, kernel32)
    with private_file.pin_windows_directory(Path("C:/run")) as held:
        assert held is True
        ((_path, _access, share, _sec, _disp, flags, _tpl),) = kernel32.opened
        assert share == win32_files.FILE_SHARE_READ | win32_files.FILE_SHARE_WRITE
        assert flags & win32_files.FILE_FLAG_BACKUP_SEMANTICS
        assert flags & win32_files.FILE_FLAG_OPEN_REPARSE_POINT
        assert kernel32.closed == []
    assert kernel32.closed == [77]


def test_kernel32_pins_nothing_missing_and_refuses_a_reparse_point(monkeypatch):
    _fallback(monkeypatch, _Kernel32(fail=2))
    with private_file.pin_windows_directory(Path("C:/gone")) as held:
        assert held is False
    _fallback(monkeypatch, _Kernel32(fail=5))
    with pytest.raises(private_file.PrivateFileError, match="can't be pinned"):
        with private_file.pin_windows_directory(Path("C:/denied")):
            pass
    kernel32 = _Kernel32(attributes=0x410)
    _fallback(monkeypatch, kernel32)
    with pytest.raises(private_file.PrivateFileError, match="a link"):
        with private_file.pin_windows_directory(Path("C:/junction")):
            pass
    assert kernel32.closed == [77]


def test_a_kernel32_handle_closes_once_and_detaches(monkeypatch):
    kernel32 = _Kernel32()
    handle = win32_files.Handle(kernel32, 77)
    handle.Close()
    handle.Close()
    assert kernel32.closed == [77]
    detached = win32_files.Handle(kernel32, 78)
    assert detached.Detach() == 78
    detached.Close()
    assert kernel32.closed == [77]
    with pytest.raises(ValueError):
        int(detached)


def test_kernel32_file_information_failure_raises_its_error():
    kernel32 = _Kernel32()
    kernel32.GetFileInformationByHandle = lambda handle, ref: 0  # type: ignore[method-assign]
    kernel32.error = 6
    _pywintypes, _con, files = win32_files.modules(kernel32, lambda: kernel32.error)
    with pytest.raises(win32_files.Win32Error) as caught:
        files.GetFileInformationByHandle(77)
    assert caught.value.winerror == 6
    assert isinstance(caught.value, _pywintypes.error)
