"""The Win32 file calls :mod:`openadapt_flow.private_file` makes, through
``kernel32`` by :mod:`ctypes`, for a Windows without pywin32: the same
``CreateFileW`` and ``GetFileInformationByHandle`` calls, flags and checks,
shaped as the ``pywintypes``, ``win32con`` and ``win32file`` modules are
(:func:`kernel32_modules`), so a missing pywin32 never weakens a check."""

from __future__ import annotations

import ctypes
from types import SimpleNamespace
from typing import Any, Callable, Optional, Union

#: ``win32con``'s constants for these calls.
GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
FILE_SHARE_READ, FILE_SHARE_WRITE, FILE_SHARE_DELETE = 0x1, 0x2, 0x4
CREATE_NEW, OPEN_EXISTING = 1, 3
FILE_ATTRIBUTE_NORMAL = 0x80
#: ``win32file``'s flags.
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000

_INVALID_HANDLE = ctypes.c_void_p(-1).value


class Win32Error(Exception):
    """A failed call, as ``pywintypes.error`` is (no ``OSError``): its
    ``winerror``, the function and the message."""

    def __init__(self, winerror: int, funcname: str) -> None:
        super().__init__(f"{funcname} failed (Windows error {winerror})")
        self.winerror = winerror
        self.funcname = funcname


class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    """``GetFileInformationByHandle``'s result (a FILETIME is two DWORDs)."""

    _fields_ = [
        ("dwFileAttributes", ctypes.c_uint32),
        ("ftCreationTime", ctypes.c_uint32 * 2),
        ("ftLastAccessTime", ctypes.c_uint32 * 2),
        ("ftLastWriteTime", ctypes.c_uint32 * 2),
        ("dwVolumeSerialNumber", ctypes.c_uint32),
        ("nFileSizeHigh", ctypes.c_uint32),
        ("nFileSizeLow", ctypes.c_uint32),
        ("nNumberOfLinks", ctypes.c_uint32),
        ("nFileIndexHigh", ctypes.c_uint32),
        ("nFileIndexLow", ctypes.c_uint32),
    ]


class Handle:
    """An open Win32 handle, as ``PyHANDLE`` is: :meth:`Detach` gives it
    up (to ``msvcrt.open_osfhandle``), :meth:`Close` closes it once."""

    def __init__(self, kernel32: Any, value: int) -> None:
        self._kernel32 = kernel32
        self._value: Optional[int] = value

    def __int__(self) -> int:
        if self._value is None:
            raise ValueError("the handle was closed or detached")
        return self._value

    def Detach(self) -> int:  # noqa: N802 - pywin32's name
        value = int(self)
        self._value = None
        return value

    def Close(self) -> None:  # noqa: N802 - pywin32's name
        value, self._value = self._value, None
        if value is not None:
            self._kernel32.CloseHandle(value)


class Files:
    """``win32file``'s ``CreateFile`` and ``GetFileInformationByHandle``
    over ``kernel32``; ``last_error`` gives the calling thread's last
    Win32 error, as ``ctypes.get_last_error`` does."""

    FILE_FLAG_BACKUP_SEMANTICS = FILE_FLAG_BACKUP_SEMANTICS
    FILE_FLAG_OPEN_REPARSE_POINT = FILE_FLAG_OPEN_REPARSE_POINT

    def __init__(self, kernel32: Any, last_error: Callable[[], int]) -> None:
        self._kernel32 = kernel32
        self._last_error = last_error

    def CreateFile(  # noqa: N802 - pywin32's name
        self,
        path: str,
        access: int,
        share: int,
        security: None,
        disposition: int,
        flags: int,
        template: None,
    ) -> Handle:
        if security is not None or template is not None:
            raise TypeError("no security attributes or template file here")
        value = self._kernel32.CreateFileW(
            path, access, share, None, disposition, flags, None
        )
        if value is None or value == _INVALID_HANDLE:
            raise Win32Error(self._last_error(), "CreateFileW")
        return Handle(self._kernel32, value)

    def GetFileInformationByHandle(  # noqa: N802 - pywin32's name
        self, handle: Union[Handle, int]
    ) -> tuple[Any, ...]:
        """pywin32's tuple: attributes, the three times, the volume, the
        size (high, low), the number of links and the file index."""
        info = BY_HANDLE_FILE_INFORMATION()
        if not self._kernel32.GetFileInformationByHandle(
            int(handle), ctypes.byref(info)
        ):
            raise Win32Error(self._last_error(), "GetFileInformationByHandle")
        return (
            info.dwFileAttributes,
            tuple(info.ftCreationTime),
            tuple(info.ftLastAccessTime),
            tuple(info.ftLastWriteTime),
            info.dwVolumeSerialNumber,
            info.nFileSizeHigh,
            info.nFileSizeLow,
            info.nNumberOfLinks,
            info.nFileIndexHigh,
            info.nFileIndexLow,
        )


def modules(kernel32: Any, last_error: Callable[[], int]) -> tuple[Any, Any, Files]:
    """``pywintypes``, ``win32con`` and ``win32file`` over ``kernel32``."""
    pywintypes = SimpleNamespace(error=Win32Error)
    win32con = SimpleNamespace(
        GENERIC_READ=GENERIC_READ,
        GENERIC_WRITE=GENERIC_WRITE,
        FILE_SHARE_READ=FILE_SHARE_READ,
        FILE_SHARE_WRITE=FILE_SHARE_WRITE,
        FILE_SHARE_DELETE=FILE_SHARE_DELETE,
        CREATE_NEW=CREATE_NEW,
        OPEN_EXISTING=OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL=FILE_ATTRIBUTE_NORMAL,
    )
    return pywintypes, win32con, Files(kernel32, last_error)


def kernel32_modules() -> tuple[Any, Any, Files]:
    """:func:`modules` over this Windows's ``kernel32`` (an ``OSError`` or
    ``AttributeError`` elsewhere), its last error kept per call."""
    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    handle = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        handle,
    ]
    kernel32.CreateFileW.restype = handle
    kernel32.GetFileInformationByHandle.argtypes = [
        handle,
        ctypes.POINTER(BY_HANDLE_FILE_INFORMATION),
    ]
    kernel32.GetFileInformationByHandle.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [handle]
    kernel32.CloseHandle.restype = ctypes.c_int
    return modules(kernel32, getattr(ctypes, "get_last_error"))
