"""The Win32 file calls :mod:`openadapt_flow.private_file` makes, through
``kernel32`` by :mod:`ctypes`, for a Windows without pywin32: the same
``CreateFileW`` and ``GetFileInformationByHandle`` calls, flags and checks,
shaped as the ``pywintypes``, ``win32con`` and ``win32file`` modules are
(:func:`kernel32_modules`), and the same owner-only security descriptor
made and read through ``advapi32`` (:class:`Security`), so a missing
pywin32 never weakens a check."""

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


class SECURITY_ATTRIBUTES(ctypes.Structure):
    """``CreateFileW``'s security attributes (24 bytes on 64-bit Windows)."""

    _fields_ = [
        ("nLength", ctypes.c_uint32),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", ctypes.c_int),
    ]


class TOKEN_USER(ctypes.Structure):
    """``GetTokenInformation(TokenUser)``'s result: the user's SID."""

    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", ctypes.c_uint32)]


class ACL_SIZE_INFORMATION(ctypes.Structure):
    """``GetAclInformation(AclSizeInformation)``'s result."""

    _fields_ = [
        ("AceCount", ctypes.c_uint32),
        ("AclBytesInUse", ctypes.c_uint32),
        ("AclBytesFree", ctypes.c_uint32),
    ]


class ACCESS_ACE(ctypes.Structure):
    """An access-allowed or access-denied ACE: its header (type, flags,
    size), its access mask and, at offset 8, its SID."""

    _fields_ = [
        ("AceType", ctypes.c_ubyte),
        ("AceFlags", ctypes.c_ubyte),
        ("AceSize", ctypes.c_uint16),
        ("Mask", ctypes.c_uint32),
        ("SidStart", ctypes.c_uint32),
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
        security: Optional["SecurityAttributes"],
        disposition: int,
        flags: int,
        template: None,
    ) -> Handle:
        if template is not None or not (
            security is None or isinstance(security, SecurityAttributes)
        ):
            raise TypeError("only these security attributes and no template file")
        value = self._kernel32.CreateFileW(
            path,
            access,
            share,
            None if security is None else security.ref(),
            disposition,
            flags,
            None,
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


#: ``advapi32``'s constants for these calls.
TOKEN_QUERY, TOKEN_USER_CLASS = 0x8, 1
SE_FILE_OBJECT = 1
OWNER_SECURITY_INFORMATION, DACL_SECURITY_INFORMATION = 0x1, 0x4
SE_DACL_PROTECTED = 0x1000
ACL_SIZE_INFORMATION_CLASS = 2
SDDL_REVISION_1 = 1
ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE = 0, 1


class SecurityAttributes:
    """A :class:`SECURITY_ATTRIBUTES` over a self-relative security
    descriptor ``LocalAlloc`` made, freed (``LocalFree``) once by
    :meth:`close`, which the caller calls once ``CreateFileW`` returned."""

    def __init__(self, kernel32: Any, descriptor: int) -> None:
        self._kernel32 = kernel32
        self._descriptor: Optional[int] = descriptor
        self.struct = SECURITY_ATTRIBUTES(
            ctypes.sizeof(SECURITY_ATTRIBUTES), descriptor, 0
        )

    def ref(self) -> Any:
        """``CreateFileW``'s ``lpSecurityAttributes``; refused once closed."""
        if self._descriptor is None:
            raise ValueError("the security descriptor was freed")
        return ctypes.byref(self.struct)

    def close(self) -> None:
        descriptor, self._descriptor = self._descriptor, None
        if descriptor is not None:
            self.struct.lpSecurityDescriptor = None
            self._kernel32.LocalFree(descriptor)

    def __del__(self) -> None:
        self.close()


class Security:
    """The current user's SID, an owner-only security descriptor and an
    open handle's owner and DACL, through ``advapi32``; every SID as its
    canonical string (``S-1-5-21-...``). A failed call raises
    :class:`Win32Error`: nothing is taken as private unchecked."""

    def __init__(
        self, advapi32: Any, kernel32: Any, last_error: Callable[[], int]
    ) -> None:
        self._advapi32 = advapi32
        self._kernel32 = kernel32
        self._last_error = last_error

    def _check(self, ok: Any, funcname: str) -> None:
        if not ok:
            raise Win32Error(self._last_error(), funcname)

    def sid_string(self, sid: Any) -> str:
        """The SID at ``sid`` as its string, the string freed."""
        text = ctypes.c_void_p()
        self._check(
            self._advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)),
            "ConvertSidToStringSidW",
        )
        try:
            if not text.value:
                raise Win32Error(0, "ConvertSidToStringSidW")
            return ctypes.wstring_at(text.value)
        finally:
            self._kernel32.LocalFree(text)

    def current_user_sid(self) -> str:
        """This process's user, from its token, closed after."""
        token = ctypes.c_void_p()
        self._check(
            self._advapi32.OpenProcessToken(
                self._kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)
            ),
            "OpenProcessToken",
        )
        try:
            buffer = ctypes.create_string_buffer(512)  # TOKEN_USER and its SID
            needed = ctypes.c_uint32()
            self._check(
                self._advapi32.GetTokenInformation(
                    token,
                    TOKEN_USER_CLASS,
                    buffer,
                    ctypes.sizeof(buffer),
                    ctypes.byref(needed),
                ),
                "GetTokenInformation",
            )
            sid = TOKEN_USER.from_buffer(buffer).Sid
            if not sid:
                raise Win32Error(0, "GetTokenInformation")
            return self.sid_string(ctypes.c_void_p(sid))
        finally:
            self._kernel32.CloseHandle(token)

    def private_attributes(self, user: str) -> SecurityAttributes:
        """``user`` owns it, and its protected DACL (no inherited ACE)
        allows ``user`` alone full access."""
        descriptor = ctypes.c_void_p()
        self._check(
            self._advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                f"O:{user}D:P(A;;FA;;;{user})",
                SDDL_REVISION_1,
                ctypes.byref(descriptor),
                None,
            ),
            "ConvertStringSecurityDescriptorToSecurityDescriptorW",
        )
        if not descriptor.value:
            raise Win32Error(0, "ConvertStringSecurityDescriptorToSecurityDescriptorW")
        return SecurityAttributes(self._kernel32, descriptor.value)

    def handle_security(
        self, handle: int
    ) -> tuple[str, bool, Optional[list[tuple[int, int, Optional[str]]]]]:
        """The open ``handle``'s owner, whether its DACL is protected and
        each ACE's type, mask and SID (``None`` for an ACE type that is not
        access-allowed or access-denied, whose SID is elsewhere), or no
        list for no DACL at all (which grants everyone)."""
        owner = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        descriptor = ctypes.c_void_p()
        code = self._advapi32.GetSecurityInfo(
            ctypes.c_void_p(handle),
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
            ctypes.byref(owner),
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(descriptor),
        )
        if code != 0:  # an error code, not a BOOL
            raise Win32Error(code, "GetSecurityInfo")
        try:
            if not owner.value or not descriptor.value:
                raise Win32Error(0, "GetSecurityInfo")
            control = ctypes.c_uint16()
            revision = ctypes.c_uint32()
            self._check(
                self._advapi32.GetSecurityDescriptorControl(
                    descriptor, ctypes.byref(control), ctypes.byref(revision)
                ),
                "GetSecurityDescriptorControl",
            )
            owner_sid = self.sid_string(owner)
            protected = bool(control.value & SE_DACL_PROTECTED)
            if not dacl.value:
                return owner_sid, False, None
            return owner_sid, protected, self._aces(dacl)
        finally:
            self._kernel32.LocalFree(descriptor)

    def _aces(self, dacl: Any) -> list[tuple[int, int, Optional[str]]]:
        size = ACL_SIZE_INFORMATION()
        self._check(
            self._advapi32.GetAclInformation(
                dacl,
                ctypes.byref(size),
                ctypes.sizeof(size),
                ACL_SIZE_INFORMATION_CLASS,
            ),
            "GetAclInformation",
        )
        aces: list[tuple[int, int, Optional[str]]] = []
        for index in range(size.AceCount):
            found = ctypes.c_void_p()
            self._check(
                self._advapi32.GetAce(dacl, index, ctypes.byref(found)),
                "GetAce",
            )
            if not found.value:
                raise Win32Error(0, "GetAce")
            ace = ACCESS_ACE.from_address(found.value)
            sid = None
            if ace.AceType in (ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE):
                start = found.value + ACCESS_ACE.SidStart.offset
                sid = self.sid_string(ctypes.c_void_p(start))
            aces.append((ace.AceType, ace.Mask, sid))
        return aces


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
        ctypes.POINTER(SECURITY_ATTRIBUTES),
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


def advapi32_security() -> Security:
    """:class:`Security` over this Windows's ``advapi32`` (an ``OSError``
    or ``AttributeError`` elsewhere), its last error kept per call."""
    windll = getattr(ctypes, "WinDLL")
    advapi32 = windll("advapi32", use_last_error=True)
    kernel32 = windll("kernel32", use_last_error=True)
    pointer, word, dword, out = (
        ctypes.c_void_p,
        ctypes.c_uint16,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
    )
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = pointer
    kernel32.LocalFree.argtypes = [pointer]
    kernel32.LocalFree.restype = pointer
    kernel32.CloseHandle.argtypes = [pointer]
    kernel32.CloseHandle.restype = ctypes.c_int
    signatures: dict[str, tuple[list[Any], Any]] = {
        "OpenProcessToken": ([pointer, dword, out], ctypes.c_int),
        "GetTokenInformation": (
            [pointer, ctypes.c_int, pointer, dword, ctypes.POINTER(dword)],
            ctypes.c_int,
        ),
        "ConvertSidToStringSidW": ([pointer, out], ctypes.c_int),
        "ConvertStringSecurityDescriptorToSecurityDescriptorW": (
            [ctypes.c_wchar_p, dword, out, ctypes.POINTER(dword)],
            ctypes.c_int,
        ),
        "GetSecurityInfo": (
            [pointer, ctypes.c_int, dword, out, out, out, out, out],
            dword,
        ),
        "GetSecurityDescriptorControl": (
            [pointer, ctypes.POINTER(word), ctypes.POINTER(dword)],
            ctypes.c_int,
        ),
        "GetAclInformation": ([pointer, pointer, dword, ctypes.c_int], ctypes.c_int),
        "GetAce": ([pointer, dword, out], ctypes.c_int),
    }
    for name, (argtypes, restype) in signatures.items():
        function = getattr(advapi32, name)
        function.argtypes = argtypes
        function.restype = restype
    return Security(advapi32, kernel32, getattr(ctypes, "get_last_error"))
