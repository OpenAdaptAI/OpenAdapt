"""Shared private-file checks for local trust and key handoffs."""

from __future__ import annotations

import contextlib
import errno
import os
import re
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Optional

if TYPE_CHECKING:
    # Imported where it is used: an import of this module stays cheap.
    from openadapt_flow import win32_files


def open_binary(
    path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
    flags: int,
    mode: int | None = None,
    *,
    dir_fd: int | None = None,
) -> int:
    """:func:`~.binary_open.open_binary`, imported where it is called so an
    import of this module stays cheap."""
    from openadapt_flow.binary_open import open_binary as opener

    return opener(path, flags, mode, dir_fd=dir_fd)


class PrivateFileAclError(ValueError):
    """The active platform cannot prove that a private file has a safe ACL."""


#: The service identities a private file's DACL may also allow: SYSTEM
#: and the Administrators group.
_SERVICE_SIDS = ("S-1-5-18", "S-1-5-32-544")


def windows_descriptor_has_private_acl(descriptor: int) -> bool:
    """Require an opened Windows file to be private to its service identity."""
    from openadapt_flow import win32_files

    try:
        import msvcrt

        get_osfhandle = getattr(msvcrt, "get_osfhandle", None)
        if not callable(get_osfhandle):
            raise AttributeError("Windows descriptor conversion is unavailable")
        handle = get_osfhandle(descriptor)
        win32security = _pywin32_security()
        if win32security is None:
            return _advapi32_private_acl(handle)
        import ntsecuritycon
        import win32api
        import win32con

        security = win32security.GetSecurityInfo(
            handle,
            win32security.SE_FILE_OBJECT,
            win32security.OWNER_SECURITY_INFORMATION
            | win32security.DACL_SECURITY_INFORMATION,
        )
        owner = security.GetSecurityDescriptorOwner()
        token = win32security.OpenProcessToken(
            win32api.GetCurrentProcess(), win32con.TOKEN_QUERY
        )
        current = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        if not win32security.EqualSid(owner, current):
            return False
        dacl = security.GetSecurityDescriptorDacl()
        if dacl is None:
            return False
        allowed = (
            current,
            *(win32security.ConvertStringSidToSid(sid) for sid in _SERVICE_SIDS),
        )
        for index in range(dacl.GetAceCount()):
            header, mask, sid = dacl.GetAce(index)
            ace_type = header[0]
            if ace_type == ntsecuritycon.ACCESS_DENIED_ACE_TYPE:
                continue
            if ace_type != ntsecuritycon.ACCESS_ALLOWED_ACE_TYPE:
                return False
            if mask and not any(win32security.EqualSid(sid, item) for item in allowed):
                return False
        return True
    except (ImportError, OSError, AttributeError, win32_files.Win32Error) as exc:
        raise PrivateFileAclError(
            "Windows private-file ACL verification is unavailable; install the "
            "OpenAdapt Windows runtime"
        ) from exc


def _advapi32_private_acl(handle: int) -> bool:
    """:func:`windows_descriptor_has_private_acl` through ``advapi32`` (a
    Windows without pywin32), its checks the same, SIDs compared as
    strings."""
    from openadapt_flow import win32_files

    security = _advapi32()
    owner, _protected, aces = security.handle_security(handle)
    current = security.current_user_sid()
    if owner != current or aces is None:
        return False
    allowed = (current, *_SERVICE_SIDS)
    for ace_type, mask, sid in aces:
        if ace_type == win32_files.ACCESS_DENIED_ACE_TYPE:
            continue
        if ace_type != win32_files.ACCESS_ALLOWED_ACE_TYPE:
            return False
        if mask and sid not in allowed:
            return False
    return True


def _pywin32_security() -> Optional[Any]:
    """pywin32's ``win32security`` when it imports, else ``None``
    (:func:`_advapi32` instead): every security check takes one or the
    other, never a mix of their SIDs. pywin32's other modules are then
    imported where they are needed, and refuse if they can't be."""
    try:
        import win32security
    except ImportError:
        return None
    return win32security


def _advapi32() -> win32_files.Security:
    """The security calls through ``advapi32`` by ``ctypes``, on Windows
    only; refused (:class:`PrivateFileError`) elsewhere or when they can't
    be loaded: nothing is taken as private unchecked."""
    if _windows():
        from openadapt_flow import win32_files

        try:
            return win32_files.advapi32_security()
        except (OSError, AttributeError):
            pass
    raise PrivateFileError(
        errno.EACCES, "Windows security checks need the OpenAdapt Windows runtime"
    )


__all__ = [
    "PrivateFileAclError",
    "PrivateFileError",
    "open_binary",
    "open_existing_windows",
    "pin_windows_directory",
    "rename_no_replace",
    "reopen_sharing_read_windows",
    "require_sole_name_windows",
    "windows_descriptor_has_private_acl",
    "write_private_atomically",
]


def read_regular_file(path: Path, *, dir_fd: int | None = None) -> bytes:
    """``path``'s bytes, from a regular file only. It is opened without
    following a symlink and without blocking (a FIFO with no writer would
    stall the reader, which holds the run's lock), and checked through the
    open descriptor before a byte is read: a FIFO, socket, device, directory
    or symlink raises ``OSError``. With ``dir_fd`` (POSIX) ``path`` is a
    name in that open directory."""
    return read_regular_file_with_stat(path, dir_fd=dir_fd)[0]


def read_regular_file_with_stat(
    path: Path, *, dir_fd: int | None = None
) -> tuple[bytes, os.stat_result]:
    """:func:`read_regular_file`, and the file as the very descriptor that
    read it saw it (``os.fstat``), never a second look by name: a file
    renamed over ``path`` meanwhile is never taken for the one read."""
    nofollow = getattr(os, "O_NOFOLLOW", None)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    # Where open can't refuse a link itself (Windows), the name is looked at
    # first, and the file opened must be the one looked at.
    seen = _regular_entry(path) if nofollow is None else None
    if dir_fd is not None and nofollow is not None:
        fd = open_binary(path, flags | nofollow, dir_fd=dir_fd)
    else:
        fd = open_binary(path, flags | (nofollow or 0))
    try:
        found = os.fstat(fd)
        if not stat.S_ISREG(found.st_mode) or (
            seen is not None and not os.path.samestat(seen, found)
        ):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        chunks = []
        while chunk := os.read(fd, 1 << 16):
            chunks.append(chunk)
        return b"".join(chunks), found
    finally:
        os.close(fd)


#: Windows: a symlink or junction, which ``os.lstat`` reports as a reparse point.
_REPARSE_POINT = 0x400


def _regular_entry(path: Path) -> os.stat_result:
    """``os.lstat(path)``, refused (``OSError``) unless it is a regular file
    and no link or reparse point."""
    seen = os.lstat(path)
    if not stat.S_ISREG(seen.st_mode) or (
        getattr(seen, "st_file_attributes", 0) & _REPARSE_POINT
    ):
        raise OSError(errno.EINVAL, "not a regular file", str(path))
    return seen


class PrivateFileError(OSError):
    """A private file can't be made private from its first byte (Windows:
    no owner-only security descriptor), so it is not made at all."""


def _windows() -> bool:
    """Whether files are made under Windows security descriptors."""
    return os.name == "nt"


def _private_security_attributes() -> object:
    """Windows ``SECURITY_ATTRIBUTES`` with a protected DACL that grants the
    current user alone full access: no inherited ACE, so a file made with it
    is private before its first byte whatever the directory grants.
    Without pywin32 it is built through ``advapi32``
    (:meth:`~.win32_files.Security.private_attributes`), to be closed once
    the file is made. Refused (:class:`PrivateFileError`) when it can't be
    built."""
    try:
        win32security = _pywin32_security()
        if win32security is None:
            security = _advapi32()
            return security.private_attributes(security.current_user_sid())
        import ntsecuritycon

        user = _current_user_sid()
        dacl = win32security.ACL()
        dacl.AddAccessAllowedAce(
            win32security.ACL_REVISION, ntsecuritycon.FILE_ALL_ACCESS, user
        )
        descriptor = win32security.SECURITY_DESCRIPTOR()
        descriptor.SetSecurityDescriptorOwner(user, False)
        descriptor.SetSecurityDescriptorDacl(True, dacl, False)
        descriptor.SetSecurityDescriptorControl(
            win32security.SE_DACL_PROTECTED, win32security.SE_DACL_PROTECTED
        )
        attributes = win32security.SECURITY_ATTRIBUTES()
        attributes.SECURITY_DESCRIPTOR = descriptor
        attributes.bInheritHandle = False
        return attributes
    except Exception as exc:  # noqa: BLE001 - any failure: no private file
        raise PrivateFileError(
            errno.EACCES, f"no owner-only Windows security descriptor: {exc}"
        ) from exc


def _current_user_sid() -> Any:
    """The current process user's SID (Windows): pywin32's, or without it
    its string through ``advapi32``."""
    win32security = _pywin32_security()
    if win32security is None:
        return _advapi32().current_user_sid()
    import win32api
    import win32con

    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), win32con.TOKEN_QUERY
    )
    return win32security.GetTokenInformation(token, win32security.TokenUser)[0]


#: ``GetVolumeInformationByHandleW``: the volume keeps the ACLs given.
_FILE_PERSISTENT_ACLS = 0x8


def _volume_persists_acls(descriptor: int) -> bool:
    """Whether the volume of the open file ``descriptor`` keeps security
    descriptors (FAT and exFAT drop them silently)."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    handle = msvcrt.get_osfhandle(descriptor)  # type: ignore[attr-defined]
    flags = wintypes.DWORD(0)
    kernel32 = getattr(ctypes, "windll").kernel32
    ok = kernel32.GetVolumeInformationByHandleW(
        wintypes.HANDLE(handle), None, 0, None, None, ctypes.byref(flags), None, 0
    )
    return bool(ok) and bool(flags.value & _FILE_PERSISTENT_ACLS)


def _handle_dacl(descriptor: int) -> tuple[bool, list[tuple[int, Any]], Any]:
    """The open file ``descriptor``'s effective DACL as Windows reports it:
    whether it is protected (no inherited ACE) and each ACE's type and SID
    (no DACL at all is unprotected and grants everyone), and its owner's
    SID (an owner is granted ``WRITE_DAC`` whatever the DACL says). SIDs
    are pywin32's, or without it strings through ``advapi32``."""
    import msvcrt

    handle = msvcrt.get_osfhandle(descriptor)  # type: ignore[attr-defined]
    win32security = _pywin32_security()
    if win32security is None:
        owner_sid, is_protected, entries = _advapi32().handle_security(handle)
        if entries is None:
            return False, [], owner_sid
        return is_protected, [(kind, sid) for kind, _mask, sid in entries], owner_sid
    found = win32security.GetSecurityInfo(
        handle,
        win32security.SE_FILE_OBJECT,
        win32security.OWNER_SECURITY_INFORMATION
        | win32security.DACL_SECURITY_INFORMATION,
    )
    owner = found.GetSecurityDescriptorOwner()
    control, _revision = found.GetSecurityDescriptorControl()
    dacl = found.GetSecurityDescriptorDacl()
    if dacl is None:
        return False, [], owner
    aces = [dacl.GetAce(index) for index in range(dacl.GetAceCount())]
    protected = bool(control & win32security.SE_DACL_PROTECTED)
    return protected, [(ace[0][0], ace[2]) for ace in aces], owner


#: ``ACCESS_ALLOWED_ACE_TYPE``.
_ACCESS_ALLOWED = 0


def _require_owner_only(descriptor: int, path: str) -> None:
    """Refuse (:class:`PrivateFileError`) unless the file just made is
    private as Windows now enforces it: its volume keeps ACLs, the current
    user owns it (another owner may rewrite its DACL), and its effective
    DACL is protected and allows the current user alone."""
    try:
        persists = _volume_persists_acls(descriptor)
        protected, aces, owner = (
            _handle_dacl(descriptor) if persists else (False, [], None)
        )
        user = _current_user_sid()
    except Exception as exc:  # noqa: BLE001 - unverifiable: not private
        raise PrivateFileError(
            errno.EACCES, f"cannot check {path} is owner-only: {exc}"
        ) from exc
    if not persists:
        raise PrivateFileError(errno.EACCES, f"{path}: the volume keeps no ACLs")
    if owner != user:
        raise PrivateFileError(errno.EACCES, f"{path}: another account owns it")
    if (
        not protected
        or not aces
        or any(kind != _ACCESS_ALLOWED or sid != user for kind, sid in aces)
    ):
        raise PrivateFileError(errno.EACCES, f"{path}: its DACL is not owner-only")


def _create_new_windows(path: str, attributes: object) -> int:
    """Make ``path`` new with ``attributes`` (:func:`_open_new_windows`)
    and give a raw-byte descriptor for writing it, once Windows reports it
    owner-only (:func:`_require_owner_only`); else, before a byte is
    written, it is closed and removed (:class:`PrivateFileError`)."""
    descriptor = _open_new_windows(path, attributes)
    try:
        _require_owner_only(descriptor, path)
    except BaseException:
        os.close(descriptor)
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return descriptor


def _open_new_windows(path: str, attributes: object) -> int:
    """Make ``path`` new (``CREATE_NEW``, never through a reparse point)
    with ``attributes`` and give a raw-byte descriptor for writing it."""
    import msvcrt

    _pywintypes, win32con, win32file = _win32()
    handle = win32file.CreateFile(
        path,
        win32con.GENERIC_READ | win32con.GENERIC_WRITE,
        0,
        attributes,
        win32con.CREATE_NEW,
        win32con.FILE_ATTRIBUTE_NORMAL | win32file.FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    return msvcrt.open_osfhandle(  # type: ignore[attr-defined,no-any-return]
        handle.Detach(), os.O_WRONLY | getattr(os, "O_BINARY", 0)
    )


#: ``GetFileInformationByHandle``: its attributes and its number of links.
_INFO_ATTRIBUTES, _INFO_LINKS = 0, 7


def _windows_error(exc: Any, path: str) -> OSError:
    """A ``pywintypes.error`` from opening ``path`` as the ``OSError``
    Python would raise (not found, access denied)."""
    code = getattr(exc, "winerror", None)
    if code in (2, 3):
        return FileNotFoundError(errno.ENOENT, "no such file", path)
    if code == 5:
        return PermissionError(errno.EACCES, "access denied", path)
    return OSError(errno.EIO, str(exc), path)


def _win32() -> tuple[Any, Any, Any]:
    """``pywintypes``, ``win32con`` and ``win32file``; on a Windows without
    pywin32 the same calls through ``kernel32`` by ``ctypes``
    (:func:`~.win32_files.kernel32_modules`). Refused
    (:class:`PrivateFileError`) without either: nothing is opened unchecked."""
    try:
        import pywintypes
        import win32con
        import win32file
    except ImportError as exc:
        if _windows():
            from openadapt_flow import win32_files

            try:
                return win32_files.kernel32_modules()
            except (OSError, AttributeError):
                pass
        raise PrivateFileError(
            errno.EACCES, "Windows file checks need the OpenAdapt Windows runtime"
        ) from exc
    return pywintypes, win32con, win32file


def open_existing_windows(
    path: str, *, write: bool, allow_extra_links: bool = False
) -> int:
    """Open the existing file ``path`` (Windows) for reading, and writing
    with ``write``, never through a reparse point, and give a raw-byte
    descriptor. Refused (:class:`PrivateFileError`, nothing read or written)
    when it is a reparse point (a symlink or junction), has more than one
    link (writing it would change another name's file), or, opened for
    writing or only for reading, is not owner-only on a volume that keeps
    ACLs (:func:`_require_owner_only`): a restored file that other accounts
    can read is never kept as a backup nor receives a report. With
    ``allow_extra_links`` a file with more names is opened, for a caller
    that removes its own staging links and then requires one name
    (:func:`require_sole_name_windows`) before a byte is read; it is then
    opened sharing delete too (never write), as Windows renames or removes
    a name of a file only when every handle open on it shares delete, and
    the caller opens it again sharing read alone before holding it
    (:func:`reopen_sharing_read_windows`)."""
    pywintypes, win32con, win32file = _win32()
    import msvcrt

    access = win32con.GENERIC_READ | (win32con.GENERIC_WRITE if write else 0)
    share = win32con.FILE_SHARE_READ
    if allow_extra_links:
        share |= win32con.FILE_SHARE_DELETE
    try:
        handle = win32file.CreateFile(
            path,
            access,
            share,
            None,
            win32con.OPEN_EXISTING,
            win32con.FILE_ATTRIBUTE_NORMAL | win32file.FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
    except pywintypes.error as exc:
        raise _windows_error(exc, path) from exc
    try:
        info = win32file.GetFileInformationByHandle(handle)
    except BaseException:
        handle.Close()
        raise
    if info[_INFO_ATTRIBUTES] & _REPARSE_POINT or (
        info[_INFO_LINKS] != 1 and not allow_extra_links
    ):
        handle.Close()
        raise PrivateFileError(errno.EACCES, f"{path}: a link, or not its only name")
    flags = (os.O_RDWR if write else os.O_RDONLY) | getattr(os, "O_BINARY", 0)
    descriptor: int = msvcrt.open_osfhandle(  # type: ignore[attr-defined]
        handle.Detach(), flags
    )
    try:
        _require_owner_only(descriptor, path)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def require_sole_name_windows(descriptor: int, path: str) -> None:
    """Refuse (:class:`PrivateFileError`) unless the file open as
    ``descriptor`` (Windows) has one name now, as its handle reports it."""
    _pywintypes, _win32con, win32file = _win32()
    import msvcrt

    handle = msvcrt.get_osfhandle(descriptor)  # type: ignore[attr-defined]
    if win32file.GetFileInformationByHandle(handle)[_INFO_LINKS] != 1:
        raise PrivateFileError(errno.EACCES, f"{path}: not its only name")


def reopen_sharing_read_windows(descriptor: int, path: str, *, write: bool) -> int:
    """Close ``descriptor`` (Windows, opened sharing delete with
    ``allow_extra_links``) and open ``path`` again sharing read alone, one
    name required (:func:`open_existing_windows`); refused
    (:class:`PrivateFileError`) unless it is the very file closed (its
    volume and file index): a file put at ``path`` in between is never
    taken for it. Windows can't narrow an open handle's sharing, and an
    open sharing read alone fails while another handle on the file writes
    or shares less, so the first handle is closed first. The file must
    hold, once reopened, the very bytes read through ``descriptor`` before
    it was closed: one rewritten in place in between is refused too. The
    handle given is at offset 0."""
    try:
        before = os.fstat(descriptor)
        held = _read_from_start(descriptor)
    finally:
        os.close(descriptor)
    again = open_existing_windows(path, write=write)
    try:
        if not os.path.samestat(os.fstat(again), before):
            raise PrivateFileError(errno.EACCES, f"{path}: replaced while reopened")
        if _read_from_start(again) != held:
            raise PrivateFileError(errno.EACCES, f"{path}: rewritten while reopened")
        os.lseek(again, 0, os.SEEK_SET)
    except BaseException:
        os.close(again)
        raise
    return again


def _read_from_start(descriptor: int) -> bytes:
    """Every byte of the file open as ``descriptor``, from its start."""
    os.lseek(descriptor, 0, os.SEEK_SET)
    chunks = []
    while chunk := os.read(descriptor, 1 << 20):
        chunks.append(chunk)
    return b"".join(chunks)


@contextlib.contextmanager
def pin_windows_directory(path: Path) -> Iterator[bool]:
    """Hold the directory ``path`` open (Windows) for the whole context,
    never through a reparse point, sharing read and write but not delete:
    while it is held the directory can't be renamed away, removed or
    replaced, so a name checked once keeps naming it. Gives whether it is
    held: a directory not there yet is held by nothing (False); one that
    can't be pinned refuses (:class:`PrivateFileError`) rather than be
    locked unpinned."""
    pywintypes, win32con, win32file = _win32()

    try:
        handle = win32file.CreateFile(
            os.fspath(path),
            win32con.GENERIC_READ,
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE,
            None,
            win32con.OPEN_EXISTING,
            win32file.FILE_FLAG_BACKUP_SEMANTICS
            | win32file.FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
    except pywintypes.error as exc:
        if not isinstance(_windows_error(exc, os.fspath(path)), FileNotFoundError):
            raise PrivateFileError(
                errno.EACCES, f"{path}: the run directory can't be pinned: {exc}"
            ) from exc
        handle = None
    if handle is None:
        yield False
        return
    try:
        info = win32file.GetFileInformationByHandle(handle)
        if info[_INFO_ATTRIBUTES] & _REPARSE_POINT:
            raise PrivateFileError(errno.EACCES, f"{path} is a link, not a directory")
        yield True
    finally:
        handle.Close()


def _create_private(path: str, dir_fd: int | None) -> int:
    """Make the new, owner-only temporary file ``path`` (exclusively, never
    through a link): on Windows with a protected owner-only DACL built first,
    refused before anything is made when that DACL can't be built."""
    if _windows():
        from openadapt_flow import win32_files

        attributes = _private_security_attributes()  # before the file exists
        try:
            return _create_new_windows(path, attributes)
        finally:
            if isinstance(attributes, win32_files.SecurityAttributes):
                attributes.close()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    return open_binary(path, flags, 0o600, dir_fd=dir_fd)


def rename_no_replace(source: str, target: str, *, dir_fd: int | None = None) -> None:
    """Rename ``source`` to ``target`` (both in ``dir_fd``'s directory, when
    given) atomically, never replacing an entry at ``target``
    (``FileExistsError``): ``renameat2(RENAME_NOREPLACE)`` on Linux,
    ``renameatx_np(RENAME_EXCL)`` on macOS, a rename (which never replaces)
    on Windows. Elsewhere, or where the file system lacks it, it refuses
    (``OSError``) rather than check and then replace."""
    if _windows():
        os.rename(source, target)
        return
    _rename_flagged(source, target, dir_fd, linux=1, darwin=0x4)


def rename_exchange(source: str, target: str, *, dir_fd: int | None = None) -> None:
    """Swap the entries ``source`` and ``target`` (both in ``dir_fd``'s
    directory, when given) atomically: ``renameat2(RENAME_EXCHANGE)`` on
    Linux, ``renameatx_np(RENAME_SWAP)`` on macOS. Elsewhere (Windows), or
    where the file system lacks it, ``OSError`` (``ENOTSUP``, ``ENOSYS``,
    ``EINVAL``); either name missing, ``FileNotFoundError``."""
    if _windows():
        raise OSError(errno.ENOTSUP, "no atomic exchange here", target)
    _rename_flagged(source, target, dir_fd, linux=2, darwin=0x2)


#: What :func:`rename_exchange` raises where it isn't supported.
NO_EXCHANGE = frozenset(
    code
    for code in (
        getattr(errno, name, None)
        for name in ("ENOTSUP", "EOPNOTSUPP", "ENOSYS", "EINVAL")
    )
    if code is not None
)


def _rename_flagged(
    source: str, target: str, dir_fd: int | None, *, linux: int, darwin: int
) -> None:
    """``renameat2`` (Linux) or ``renameatx_np`` (macOS) with a flag."""
    import ctypes
    import sys

    if sys.platform == "linux":
        name, flag, here = "renameat2", linux, -100
    elif sys.platform == "darwin":
        name, flag, here = "renameatx_np", darwin, -2
    else:
        raise OSError(errno.ENOTSUP, "no flagged atomic rename here", target)
    operation = getattr(ctypes.CDLL(None, use_errno=True), name, None)
    if operation is None:
        raise OSError(errno.ENOTSUP, "no flagged atomic rename here", target)
    operation.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    operation.restype = ctypes.c_int
    directory = here if dir_fd is None else dir_fd
    if operation(directory, os.fsencode(source), directory, os.fsencode(target), flag):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), target)


def write_private_atomically(
    directory: Path,
    name: str,
    data: bytes,
    *,
    dir_fd: int | None = None,
    mode: int = 0o600,
    overwrite: bool = True,
    before_replace: Optional[Callable[[], None]] = None,
    exchange: Optional[Callable[[str, int | None], None]] = None,
    after_replace: Optional[Callable[[], None]] = None,
) -> bool:
    """Publish ``data`` as ``name`` in ``directory`` whole or not at all.

    The bytes go into a fresh temporary file made exclusively, never through
    a link, and owner-only before its first byte (``0o600`` whatever the
    umask; on Windows a protected DACL for the current user alone, no ACE
    inherited from the directory, or nothing is made,
    :class:`PrivateFileError`); they are fsynced, given ``mode``, and only
    then take the final name: by ``os.replace``, or with ``overwrite=False``
    by a link that never overwrites an existing file (False then, the
    existing file kept), or where hard links are unsupported by an atomic
    no-replace rename (:func:`rename_no_replace`), else refused. A crash at
    any point leaves the old file or the complete new one, never a partial
    one. With ``dir_fd`` (an open handle on ``directory``) every step goes
    through it, so a directory renamed away and replaced at its name
    meanwhile is never written into. ``before_replace`` runs once the bytes
    are staged and fsynced, right before they take the name: when it raises,
    the temporary file is removed and the name is left as it is.

    With ``exchange`` (and ``overwrite``) the bytes take the name by an
    atomic swap (:func:`rename_exchange`), and ``exchange`` is then given
    the temporary name (and the ``dir_fd`` it is in), which holds the very
    file the swap displaced: when
    it raises, the two are swapped back (the displaced file at its name
    again, losslessly) and it propagates; else the displaced file is
    removed; when the swap back fails the displaced file stays at the
    temporary name, never removed, and when what the swap back takes from
    the name is not the file staged (a restore renamed over it after the
    swap) that restore is swapped right back, the displaced file kept at
    the temporary name: neither is removed. Where no swap is supported nothing is
    replaced (``OSError``, :data:`NO_EXCHANGE`): no other step checks the
    very file a replace displaces, so one renamed in right before it (a
    completed restore) would be lost, and no second name is ever made.

    With ``after_replace`` (and ``overwrite``) instead, a check of something
    else than the file displaced runs once the bytes take the name, by a
    swap, swapped back when it raises (:func:`_swap_in`): until the
    check passes the file replaced stays whole on disk under the temporary
    name, so a process cut off right after the swap still leaves it, and a
    failed check puts back only that very file, never recreating a name
    moved away meanwhile. Where no swap is supported nothing is replaced
    (``OSError``, :data:`NO_EXCHANGE`)."""
    if dir_fd is not None and os.open not in os.supports_dir_fd:
        dir_fd = None
    base = Path(".") if dir_fd is not None else Path(directory)
    temporary = os.fspath(base / _staging_name(name))
    final = os.fspath(base / name)
    descriptor = _create_private(temporary, dir_fd)
    published = False
    kept: list[str] = []  # names holding a displaced file not yet back
    try:
        with os.fdopen(descriptor, "wb") as handle:
            if os.name == "posix":
                os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            if mode != 0o600 and os.name == "posix":
                os.fchmod(handle.fileno(), mode)
        if before_replace is not None:
            before_replace()
        if overwrite and exchange is not None:
            _swap_in(temporary, final, dir_fd, exchange, kept, data)
            published = True
        elif overwrite and after_replace is not None:
            _swap_in(
                temporary, final, dir_fd, lambda _n, _f: after_replace(), kept, data
            )
            published = True
        elif overwrite:
            os.replace(temporary, final, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            published = True
        else:
            try:
                os.link(temporary, final, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                published = True
            except FileExistsError:
                pass
            except OSError:
                # No hard links here (FAT, exFAT, some network mounts): an
                # atomic rename that never replaces, or nothing. A check for
                # absence and then a replace could overwrite a file put there
                # between the two.
                try:
                    rename_no_replace(temporary, final, dir_fd=dir_fd)
                    published = True
                except FileExistsError:
                    pass
    finally:
        if temporary not in kept and (
            not published
            or not overwrite
            or exchange is not None
            or after_replace is not None
        ):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=dir_fd)
    _fsync_directory(directory, dir_fd)
    return published


def _staging_name(name: str) -> str:
    """A fresh staging name for ``name`` (:func:`write_private_atomically`)."""
    return f".{name}.{os.getpid()}.{os.urandom(8).hex()}.tmp"


def drop_staging_links(
    directory: Path, name: str, descriptor: int, *, dir_fd: int | None = None
) -> None:
    """Remove the staging names of ``name`` in ``directory`` (``dir_fd``,
    when given) that are links to the very file open as ``descriptor``: a
    publication with ``overwrite=False`` links its staging file to ``name``
    and only then unlinks it, so a process cut off in between leaves the
    complete file with a second name, its own staging one. Only a name of
    :func:`_staging_name`'s shape for ``name``, on the file opened, is ever
    removed; any other link stays (the file's link count then still says
    so). For a caller holding the lock every publication of ``name`` takes,
    so no live publication's staging file is removed."""
    pattern = re.compile(rf"\.{re.escape(name)}\.\d+\.[0-9a-f]{{16}}\.tmp")
    opened = os.fstat(descriptor)
    where: Any = dir_fd if dir_fd is not None else os.fspath(directory)
    for entry in os.listdir(where):
        if not pattern.fullmatch(entry):
            continue
        target = entry if dir_fd is not None else os.path.join(directory, entry)
        try:
            found = os.stat(target, dir_fd=dir_fd, follow_symlinks=False)
            if os.path.samestat(found, opened):
                _unlink_if_same(target, name, opened, dir_fd)
        except FileNotFoundError:
            continue


def _unlink_if_same(
    target: str, name: str, opened: os.stat_result, dir_fd: int | None
) -> None:
    """Remove the staging name ``target`` only as the file ``opened`` is: it
    is first moved to a fresh unguessable staging name of ``name`` (one a
    process cut off here leaves is removed by the next cleanup), never
    replacing one, and that name is looked at; the very file is unlinked by
    it, anything else (a file renamed onto ``target`` after it was looked
    at) is moved back, never removed. Where the move can't be made it stays
    (its link still counts)."""
    quarantine = os.path.join(os.path.dirname(target), _staging_name(name))
    try:
        rename_no_replace(target, quarantine, dir_fd=dir_fd)
    except OSError:
        return
    found = os.stat(quarantine, dir_fd=dir_fd, follow_symlinks=False)
    if os.path.samestat(found, opened):
        os.unlink(quarantine, dir_fd=dir_fd)
        return
    # Not the backup's link: back at its name, or, when that name is taken
    # again meanwhile, kept under the quarantine name, never removed.
    with contextlib.suppress(OSError):
        rename_no_replace(quarantine, target, dir_fd=dir_fd)


def _swap_in(
    temporary: str,
    final: str,
    dir_fd: int | None,
    check: Callable[[str, int | None], None],
    kept: list[str],
    data: bytes,
) -> None:
    """Swap ``temporary`` (staged with ``data``) in at ``final`` atomically and run ``check`` on the
    file it displaced (now at ``temporary``), swapped back when ``check``
    raises (:func:`_swap_back`). Where no swap is supported nothing is
    replaced (``OSError``): no other step checks the very file a replace
    displaces, and a plain replace would leave the file it replaced nowhere
    on disk until the check passes (lost to a crash in between) and, when
    the check fails, could only write it back by name, recreating a file
    moved away meanwhile. The displaced file is removed only once ``check``
    passes; one that can't be put back stays on disk under the name it
    holds (listed in ``kept``), never removed."""
    staged = os.stat(temporary, dir_fd=dir_fd, follow_symlinks=False)
    rename_exchange(temporary, final, dir_fd=dir_fd)
    kept.append(temporary)
    try:
        check(temporary, dir_fd)
    except BaseException:
        _swap_back(temporary, final, dir_fd, staged, kept, data)
        raise
    kept.remove(temporary)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(temporary, dir_fd=dir_fd)


def _swap_back(
    temporary: str,
    final: str,
    dir_fd: int | None,
    staged: os.stat_result,
    kept: list[str],
    data: bytes,
) -> None:
    """Undo :func:`_swap_in`'s swap: the displaced file back at ``final``,
    and what was at ``final`` to ``temporary``, removed only when it is the
    file staged (``staged``) still holding exactly the bytes staged
    (``data``). Anything else there (a restore renamed over ``final`` after
    the swap, or one written into the staged file in place at ``final``) is
    swapped right back to ``final``, and the displaced file stays at
    ``temporary`` (in ``kept``): neither removed."""
    rename_exchange(temporary, final, dir_fd=dir_fd)
    try:
        ours = (
            os.path.samestat(
                os.stat(temporary, dir_fd=dir_fd, follow_symlinks=False), staged
            )
            and read_regular_file(Path(temporary), dir_fd=dir_fd) == data
        )
    except OSError:
        ours = False
    if ours:
        kept.remove(temporary)
        return
    rename_exchange(temporary, final, dir_fd=dir_fd)


def _fsync_directory(directory: Path, dir_fd: int | None) -> None:
    """Persist ``directory``'s entries where the platform can."""
    if dir_fd is not None:
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
        return
    try:
        handle = open_binary(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(handle)
    except OSError:
        pass
    finally:
        os.close(handle)
