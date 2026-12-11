"""R71: on a Windows without pywin32 a private file's owner-only security
descriptor is made, and an open file's owner and DACL are read, through
``advapi32`` by ``ctypes``, with the same checks pywin32's calls get: the
current user owns it, its DACL is protected and allows that user alone
(and, for a service key, SYSTEM and Administrators), and any failed call
refuses."""

from __future__ import annotations

import ctypes
import sys
from typing import Any, Optional

import pytest

from openadapt_flow import private_file, win32_files

from .test_execute_key_role_r70 import _fallback, _Kernel32

_ME, _OTHER = "S-1-5-21-1-2-3-1001", "S-1-5-21-1-2-3-1002"
_SYSTEM, _ADMINS = "S-1-5-18", "S-1-5-32-544"
_FULL = 0x1F01FF


def _value(pointer: Any) -> Optional[int]:
    return getattr(pointer, "value", pointer)


class _Advapi32:
    """``advapi32`` and the ``kernel32`` calls :class:`win32_files.Security`
    makes, over real memory: SIDs, ACEs and descriptors are addresses of
    buffers kept here, and every ``LocalFree`` and ``CloseHandle`` is kept."""

    def __init__(
        self,
        *,
        owner: str = _ME,
        aces: Optional[list[tuple[int, int, str]]] = None,
        control: int = win32_files.SE_DACL_PROTECTED,
        dacl: bool = True,
        info_code: int = 0,
        sddl_ok: bool = True,
    ) -> None:
        self._kept: list[Any] = []
        self._sids: dict[int, str] = {}
        self.strings: set[int] = set()
        self.freed: list[Optional[int]] = []
        self.closed: list[Optional[int]] = []
        self.sddl: list[str] = []
        self.error = 0
        self.owner, self.control, self.info_code = owner, control, info_code
        self.has_dacl, self.sddl_ok = dacl, sddl_ok
        self.descriptor = self._alloc(64)
        self.dacl = self._alloc(8)
        self.aces = [
            self._ace(kind, mask, sid)
            for kind, mask, sid in (aces if aces is not None else [(0, _FULL, _ME)])
        ]

    def _alloc(self, size: int) -> int:
        buffer = ctypes.create_string_buffer(size)
        self._kept.append(buffer)
        return ctypes.addressof(buffer)

    def _sid(self, text: str) -> int:
        address = self._alloc(16)
        self._sids[address] = text
        return address

    def _ace(self, kind: int, mask: int, sid: str) -> int:
        address = self._alloc(32)
        ace = win32_files.ACCESS_ACE.from_address(address)
        ace.AceType, ace.Mask = kind, mask
        self._sids[address + 8] = sid
        return address

    # kernel32

    def GetCurrentProcess(self) -> int:  # noqa: N802
        return -1

    def LocalFree(self, pointer: Any) -> None:  # noqa: N802
        self.freed.append(_value(pointer))

    def CloseHandle(self, handle: Any) -> int:  # noqa: N802
        self.closed.append(_value(handle))
        return 1

    # advapi32

    def OpenProcessToken(self, process: Any, access: int, out: Any) -> int:  # noqa: N802
        assert (process, access) == (-1, win32_files.TOKEN_QUERY)
        out._obj.value = 0x55
        return 1

    def GetTokenInformation(  # noqa: N802
        self, token: Any, kind: int, buffer: Any, size: int, _needed: Any
    ) -> int:
        assert (_value(token), kind) == (0x55, win32_files.TOKEN_USER_CLASS)
        assert size >= ctypes.sizeof(win32_files.TOKEN_USER)
        win32_files.TOKEN_USER.from_buffer(buffer).Sid = self._sid(_ME)
        return 1

    def ConvertSidToStringSidW(self, sid: Any, out: Any) -> int:  # noqa: N802
        text = ctypes.create_unicode_buffer(self._sids[_value(sid) or 0])
        self._kept.append(text)
        out._obj.value = ctypes.addressof(text)
        self.strings.add(ctypes.addressof(text))
        return 1

    def ConvertStringSecurityDescriptorToSecurityDescriptorW(  # noqa: N802
        self, sddl: str, revision: int, out: Any, size: None
    ) -> int:
        assert (revision, size) == (win32_files.SDDL_REVISION_1, None)
        self.sddl.append(sddl)
        if not self.sddl_ok:
            self.error = 1336  # ERROR_INVALID_ACL
            return 0
        out._obj.value = self.descriptor
        return 1

    def GetSecurityInfo(  # noqa: N802
        self,
        handle: Any,
        kind: int,
        info: int,
        owner: Any,
        group: None,
        dacl: Any,
        sacl: None,
        descriptor: Any,
    ) -> int:
        assert _value(handle) == 77 and kind == win32_files.SE_FILE_OBJECT
        assert info == (
            win32_files.OWNER_SECURITY_INFORMATION
            | win32_files.DACL_SECURITY_INFORMATION
        )
        assert group is None and sacl is None
        if self.info_code:
            return self.info_code
        owner._obj.value = self._sid(self.owner)
        dacl._obj.value = self.dacl if self.has_dacl else None
        descriptor._obj.value = self.descriptor
        return 0

    def GetSecurityDescriptorControl(  # noqa: N802
        self, descriptor: Any, control: Any, revision: Any
    ) -> int:
        assert _value(descriptor) == self.descriptor
        control._obj.value, revision._obj.value = self.control, 1
        return 1

    def GetAclInformation(  # noqa: N802
        self, dacl: Any, info: Any, size: int, kind: int
    ) -> int:
        assert _value(dacl) == self.dacl
        assert (size, kind) == (12, win32_files.ACL_SIZE_INFORMATION_CLASS)
        info._obj.AceCount = len(self.aces)
        return 1

    def GetAce(self, dacl: Any, index: int, out: Any) -> int:  # noqa: N802
        assert _value(dacl) == self.dacl
        out._obj.value = self.aces[index]
        return 1


def _without_pywin32(monkeypatch: pytest.MonkeyPatch, advapi32: _Advapi32) -> Any:
    """Windows without pywin32: files through r70's ``kernel32`` double,
    security through ``advapi32``; the owner-only check left real."""
    check = private_file._require_owner_only
    kernel32 = _Kernel32()
    _fallback(monkeypatch, kernel32)
    monkeypatch.setattr(private_file, "_require_owner_only", check)
    for name in ("ntsecuritycon", "win32api", "win32con", "win32security"):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setattr(
        win32_files,
        "advapi32_security",
        lambda: win32_files.Security(advapi32, advapi32, lambda: advapi32.error),
    )
    monkeypatch.setattr(private_file, "_volume_persists_acls", lambda _fd: True)
    return kernel32


def test_the_structures_are_laid_out_as_windows_does():
    pointer = ctypes.sizeof(ctypes.c_void_p)
    assert ctypes.sizeof(win32_files.SECURITY_ATTRIBUTES) == 3 * pointer
    assert win32_files.SECURITY_ATTRIBUTES.lpSecurityDescriptor.offset == pointer
    assert win32_files.TOKEN_USER.Attributes.offset == pointer
    assert ctypes.sizeof(win32_files.ACL_SIZE_INFORMATION) == 12
    assert win32_files.ACCESS_ACE.Mask.offset == 4
    assert win32_files.ACCESS_ACE.SidStart.offset == 8


def test_a_private_file_is_made_owner_only_through_advapi32(monkeypatch):
    advapi32 = _Advapi32()
    kernel32 = _without_pywin32(monkeypatch, advapi32)
    assert private_file._create_private("C:/run/report.json.tmp", None) == 77
    assert advapi32.sddl == [f"O:{_ME}D:P(A;;FA;;;{_ME})"]
    ((path, _access, share, security, disposition, flags, template),) = kernel32.opened
    assert (path, share, template) == ("C:/run/report.json.tmp", 0, None)
    assert disposition == win32_files.CREATE_NEW
    assert flags & win32_files.FILE_FLAG_OPEN_REPARSE_POINT
    attributes = security._obj
    assert isinstance(attributes, win32_files.SECURITY_ATTRIBUTES)
    assert attributes.nLength == ctypes.sizeof(win32_files.SECURITY_ATTRIBUTES)
    assert attributes.bInheritHandle == 0
    # The descriptor CreateFileW got is freed once it returned, as is every
    # SID string, and the token is closed.
    assert attributes.lpSecurityDescriptor is None
    assert advapi32.freed.count(advapi32.descriptor) == 2  # made, then read
    assert advapi32.strings <= set(advapi32.freed)
    assert advapi32.closed == [0x55, 0x55]


def test_a_descriptor_that_cannot_be_built_makes_nothing(monkeypatch):
    advapi32 = _Advapi32(sddl_ok=False)
    kernel32 = _without_pywin32(monkeypatch, advapi32)
    with pytest.raises(private_file.PrivateFileError, match="1336"):
        private_file._create_private("C:/run/report.json.tmp", None)
    assert kernel32.opened == [] and advapi32.closed == [0x55]


def test_an_owner_only_protected_dacl_is_accepted(monkeypatch):
    advapi32 = _Advapi32()
    _without_pywin32(monkeypatch, advapi32)
    private_file._require_owner_only(77, "C:/run/report.json")
    assert private_file._handle_dacl(77) == (True, [(0, _ME)], _ME)
    assert advapi32.descriptor in advapi32.freed
    assert advapi32.strings <= set(advapi32.freed)


@pytest.mark.parametrize(
    ("found", "refused"),
    [
        ({"control": 0}, "not owner-only"),
        ({"dacl": False}, "not owner-only"),
        ({"aces": []}, "not owner-only"),
        ({"aces": [(0, _FULL, _ME), (0, 0x1, _OTHER)]}, "not owner-only"),
        ({"aces": [(0, _FULL, _ME), (1, _FULL, _OTHER)]}, "not owner-only"),
        ({"aces": [(0, _FULL, _ME), (0, _FULL, _SYSTEM)]}, "not owner-only"),
        ({"aces": [(0, _FULL, _ME), (5, _FULL, _ME)]}, "not owner-only"),
        ({"owner": _OTHER}, "another account owns it"),
        ({"info_code": 5}, "GetSecurityInfo failed"),
    ],
    ids=[
        "unprotected",
        "null_dacl",
        "empty_dacl",
        "foreign_allow",
        "foreign_deny",
        "system_allow",
        "object_ace",
        "foreign_owner",
        "get_security_info_error",
    ],
)
def test_anything_but_owner_only_is_refused(monkeypatch, found, refused):
    advapi32 = _Advapi32(**found)
    _without_pywin32(monkeypatch, advapi32)
    with pytest.raises(private_file.PrivateFileError, match=refused):
        private_file._require_owner_only(77, "C:/run/report.json")
    if not found.get("info_code"):
        assert advapi32.descriptor in advapi32.freed


@pytest.mark.parametrize(
    ("found", "private"),
    [
        ({}, True),
        ({"aces": [(0, _FULL, _ME), (0, _FULL, _SYSTEM), (0, _FULL, _ADMINS)]}, True),
        ({"aces": [(0, _FULL, _ME), (1, _FULL, _OTHER)]}, True),
        ({"aces": [(0, _FULL, _ME), (0, 0, _OTHER)]}, True),
        ({"aces": [(0, _FULL, _ME), (0, 0x1, _OTHER)]}, False),
        ({"aces": [(0, _FULL, _ME), (5, _FULL, _ME)]}, False),
        ({"dacl": False}, False),
        ({"owner": _OTHER}, False),
    ],
    ids=[
        "owner_only",
        "system_and_admins",
        "foreign_deny",
        "foreign_no_access",
        "foreign_allow",
        "object_ace",
        "null_dacl",
        "foreign_owner",
    ],
)
def test_a_service_key_acl_is_checked_through_advapi32(monkeypatch, found, private):
    advapi32 = _Advapi32(**found)
    _without_pywin32(monkeypatch, advapi32)
    assert private_file.windows_descriptor_has_private_acl(77) is private
    assert advapi32.descriptor in advapi32.freed


def test_a_failed_security_call_refuses_the_service_key(monkeypatch):
    _without_pywin32(monkeypatch, _Advapi32(info_code=5))
    with pytest.raises(private_file.PrivateFileAclError):
        private_file.windows_descriptor_has_private_acl(77)


def test_without_pywin32_or_windows_the_security_checks_refuse(monkeypatch):
    for name in ("ntsecuritycon", "win32api", "win32con", "win32security"):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setattr(private_file, "_windows", lambda: False)
    with pytest.raises(private_file.PrivateFileError, match="Windows runtime"):
        private_file._advapi32()
    with pytest.raises(private_file.PrivateFileError):
        private_file._private_security_attributes()
    monkeypatch.setattr(private_file, "_windows", lambda: True)
    monkeypatch.setattr(
        win32_files, "advapi32_security", lambda: getattr(ctypes, "no_windll")
    )
    with pytest.raises(private_file.PrivateFileError, match="Windows runtime"):
        private_file._current_user_sid()


def test_pywin32_security_is_used_when_it_imports(monkeypatch):
    win32security = object()
    monkeypatch.setitem(sys.modules, "win32security", win32security)
    monkeypatch.setattr(
        win32_files, "advapi32_security", lambda: pytest.fail("advapi32 used")
    )
    assert private_file._pywin32_security() is win32security
    # pywin32 half there is refused, never completed through advapi32.
    for name in ("ntsecuritycon", "win32api", "win32con"):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setattr(private_file, "_windows", lambda: True)
    with pytest.raises(private_file.PrivateFileError):
        private_file._private_security_attributes()
    with pytest.raises(ImportError):
        private_file._current_user_sid()


def test_security_attributes_are_freed_once_and_never_used_after():
    advapi32 = _Advapi32()
    attributes = win32_files.SecurityAttributes(advapi32, advapi32.descriptor)
    assert attributes.ref()._obj is attributes.struct
    attributes.close()
    attributes.close()
    assert advapi32.freed == [advapi32.descriptor]
    with pytest.raises(ValueError):
        attributes.ref()
    files = win32_files.Files(_Kernel32(), lambda: 0)
    with pytest.raises(TypeError):
        files.CreateFile("C:/x", 0, 0, object(), 1, 0, None)  # type: ignore[arg-type]
