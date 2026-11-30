"""One conservative completeness contract for native UIA value consumers.

A provider value is complete only when two identity-bound Unicode native
extent/full reads agree with two exact UIA reads. A disagreement is unavailable,
never an instruction to prefer one source. No names, normalization or truncation
are used. The caller also supplies its current focus/window identity guard.
"""

import ctypes
import hashlib
import time
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any, Callable, Protocol, TypeVar

MAX_UTF16_UNITS = 65536
PROOF_SCHEMA = "openadapt.native-value-completeness/v3"
IS_PASSWORD_PROPERTY = 30019
VALUE_PATTERN_ID = 10002
# Win32 EDIT password evidence: the ES_PASSWORD style and EM_GETPASSWORDCHAR.
ES_PASSWORD = 0x0020
EM_GETPASSWORDCHAR = 0x00D2
_EDIT_CLASSES = frozenset({"edit", "richedit20w", "richedit50w", "richedit60w"})


def utf16_bytes(value: str) -> bytes:
    return value.encode("utf-16-le", errors="surrogatepass")


class StructureEvidence(Enum):
    NON_VALUE = "non_value"
    OTHER_TYPE = "other_type"
    VALUE_PRESENT = "value_present"
    VALUE_UNKNOWN = "value_unknown"


class EditEvidence(Enum):
    PLAIN = "plain"
    NO_HANDLE = "no_handle"
    NON_EDIT = "non_edit"
    CLASS_UNAVAILABLE = "class_unavailable"
    STYLE_UNAVAILABLE = "style_unavailable"
    OWNER_UNAVAILABLE = "owner_unavailable"
    MASK_QUERY_UNAVAILABLE = "mask_query_unavailable"
    PROTECTED = "protected"
    UNAVAILABLE = "unavailable"


class SensitivityStage(Enum):
    """Fixed guest-only diagnostics for the strict census; never provider data."""

    PROPERTY_QUERY = "sensitivity_property_query"
    PROVIDER_REFUSAL = "sensitivity_provider_refusal"
    MISSING_STATUS = "sensitivity_missing_status"
    UNRECOGNIZED_STATUS = "sensitivity_unrecognized_status"
    STRUCTURE_QUERY = "sensitivity_structure_query"
    NATIVE_EDIT = "sensitivity_native_edit"
    RECHECK = "sensitivity_recheck"


class ValueUnavailable(Exception):
    """A specific absence of completeness evidence; never carries field text."""

    census_stage: SensitivityStage | None = None
    structure_evidence: StructureEvidence | None = None
    edit_evidence: EditEvidence | None = None

    def native_edit_census_label(self) -> str:
        structure, edit = self.structure_evidence, self.edit_evidence
        if type(structure) is StructureEvidence and type(edit) is EditEvidence:
            return f"sensitivity_native_edit/{structure.value}/{edit.value}"
        return SensitivityStage.NATIVE_EDIT.value


@dataclass(frozen=True)
class NativeOwner:
    hwnd: int
    pid: int
    thread: int


@dataclass(frozen=True)
class NativeRead:
    owner: NativeOwner
    extent: int
    copied: int
    value: str


@dataclass(frozen=True)
class ValueProof:
    schema: str
    method: str
    hwnd: int
    pid: int
    thread: int
    utf16_units: int
    sha256_utf16le: str
    native_reads: int = 2
    uia_reads: int = 2

    def payload(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CompleteValue:
    complete: bool
    value: str | None
    reason: str | None
    proof: ValueProof | None


class NativeTextReader(Protocol):
    def owner(self, hwnd: int) -> NativeOwner: ...
    def read(self, owner: NativeOwner, *, guard: Callable[[], None]) -> NativeRead: ...


class Win32TextReader:
    """Bounded Unicode WM_GETTEXTLENGTH/WM_GETTEXT, without sending input.

    Only a real Unicode HWND owned by the bound UIA PID is accepted. The length
    may overestimate for some controls; exact copied count and UTF-16 length
    must agree or the observation is refused. Every message has a timeout.
    """

    def __init__(self) -> None:
        from ctypes import wintypes

        load = getattr(ctypes, "WinDLL", None)
        if load is None:
            raise ValueUnavailable("native_api_unavailable")
        self._user = load("user32", use_last_error=True)
        self._user.IsWindow.argtypes = [wintypes.HWND]
        self._user.IsWindow.restype = wintypes.BOOL
        self._user.IsWindowUnicode.argtypes = [wintypes.HWND]
        self._user.IsWindowUnicode.restype = wintypes.BOOL
        self._user.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self._user.GetWindowThreadProcessId.restype = wintypes.DWORD
        self._user.SendMessageTimeoutW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        self._user.SendMessageTimeoutW.restype = ctypes.c_ssize_t
        self._user.GetClassNameW.argtypes = [
            wintypes.HWND,
            wintypes.LPWSTR,
            ctypes.c_int,
        ]
        self._user.GetClassNameW.restype = ctypes.c_int
        self._user.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        self._user.GetWindowLongW.restype = wintypes.LONG

    def owner(self, hwnd: int) -> NativeOwner:
        from ctypes import wintypes

        if not self._user.IsWindow(hwnd) or not self._user.IsWindowUnicode(hwnd):
            raise ValueUnavailable("native_window_unavailable_or_not_unicode")
        pid = wintypes.DWORD()
        thread = self._user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not thread or not pid.value:
            raise ValueUnavailable("native_owner_unavailable")
        return NativeOwner(hwnd, int(pid.value), int(thread))

    def _message(
        self, hwnd: int, message: int, count: int = 0, pointer: int = 0
    ) -> int:
        result = ctypes.c_size_t()
        # BLOCK | ABORTIFHUNG | ERRORONEXIT. No input, focus or value mutation.
        accepted = self._user.SendMessageTimeoutW(
            hwnd, message, count, pointer, 0x23, 1000, ctypes.byref(result)
        )
        if not accepted:
            raise ValueUnavailable("native_text_timeout_or_failure")
        return int(result.value)

    def plain_edit(self, hwnd: int) -> bool:
        """True only for a Unicode EDIT window that shows its text.

        Its class is a Win32 or WinForms EDIT/RichEdit class, its style has no
        ES_PASSWORD, and EM_GETPASSWORDCHAR answers 0 within the timeout. Any
        other class, a failed call or a password character is False.
        """
        return self._plain_edit_evidence(hwnd) is EditEvidence.PLAIN

    def _plain_edit_evidence(self, hwnd: int) -> EditEvidence:
        self.owner(hwnd)
        name = ctypes.create_unicode_buffer(257)
        if not 0 < self._user.GetClassNameW(hwnd, name, 257) < 257:
            return EditEvidence.CLASS_UNAVAILABLE
        if not _edit_class(name.value):
            return EditEvidence.NON_EDIT
        # A zero GWL_STYLE is valid only when the call left no Win32 error.
        getattr(ctypes, "set_last_error")(0)
        style = self._user.GetWindowLongW(hwnd, -16)  # GWL_STYLE
        if style == 0 and getattr(ctypes, "get_last_error")() != 0:
            return EditEvidence.STYLE_UNAVAILABLE
        if style & ES_PASSWORD or self._message(hwnd, EM_GETPASSWORDCHAR) != 0:
            return EditEvidence.PROTECTED
        return EditEvidence.PLAIN

    def read(self, owner: NativeOwner, *, guard: Callable[[], None]) -> NativeRead:
        def unchanged() -> None:
            if self.owner(owner.hwnd) != owner:
                raise ValueUnavailable("native_owner_changed")
            # Extent and full-text messages are separate provider calls.
            # Recheck sensitivity after ownership and before each message.
            guard()

        unchanged()
        extent = self._message(owner.hwnd, 0x000E)
        unchanged()
        if not 0 <= extent <= MAX_UTF16_UNITS:
            raise ValueUnavailable("value_exceeds_limit")
        # Win32 WCHAR is always two bytes, including when protocol-tested on a
        # host where ctypes.c_wchar is four bytes. Decode exact copied units.
        buffer = (ctypes.c_uint16 * (extent + 1))()
        copied = self._message(owner.hwnd, 0x000D, extent + 1, ctypes.addressof(buffer))
        unchanged()
        if copied != extent or buffer[extent] != 0:
            raise ValueUnavailable("native_extent_or_copy_incomplete")
        value = ctypes.string_at(ctypes.addressof(buffer), copied * 2).decode(
            "utf-16-le", errors="surrogatepass"
        )
        if len(utf16_bytes(value)) // 2 != extent or "\x00" in value:
            raise ValueUnavailable("native_extent_or_copy_incomplete")
        return NativeRead(owner, extent, copied, value)


def _edit_class(name: str) -> bool:
    """A Win32 EDIT/RichEdit class, or WinForms' ``WindowsForms10.EDIT.app...``."""
    parts = name.casefold().split(".")
    if len(parts) > 2 and parts[0].startswith("windowsforms") and parts[2] == "app":
        return parts[1] in _EDIT_CLASSES
    return len(parts) == 1 and parts[0] in _EDIT_CLASSES


_PASSWORD_EVIDENCE: list[Any] = []


def _native_edit_evidence(control: Any) -> EditEvidence:
    """Win32 evidence for a provider that does not support IsPassword."""
    hwnd = control.NativeWindowHandle
    if not _positive_int(hwnd):
        return EditEvidence.NO_HANDLE
    if not _PASSWORD_EVIDENCE:
        _PASSWORD_EVIDENCE.append(Win32TextReader())
    reader = _PASSWORD_EVIDENCE[0]
    if type(reader) is Win32TextReader:
        probe = getattr(reader, "_plain_edit_evidence", None)
        if callable(probe):
            try:
                evidence = probe(hwnd)
            except ValueUnavailable as exc:
                # The native reader already distinguishes these failed calls.
                # Never emit its exception or anything returned by a provider.
                if exc.args == ("native_text_timeout_or_failure",):
                    return EditEvidence.MASK_QUERY_UNAVAILABLE
                if exc.args in (
                    ("native_window_unavailable_or_not_unicode",),
                    ("native_owner_unavailable",),
                ):
                    return EditEvidence.OWNER_UNAVAILABLE
                return EditEvidence.UNAVAILABLE
            return (
                evidence if type(evidence) is EditEvidence else EditEvidence.UNAVAILABLE
            )
    # Readers with only the original boolean interface still use that proof.
    plain = getattr(reader, "plain_edit", None)
    if callable(plain) and plain(hwnd) is True:
        return EditEvidence.PLAIN
    return EditEvidence.UNAVAILABLE


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _identity(control: Any) -> tuple[int, int, tuple[int, ...]]:
    hwnd, pid = control.NativeWindowHandle, control.ProcessId
    runtime = control.GetRuntimeId()
    if (
        not _positive_int(hwnd)
        or not _positive_int(pid)
        or not isinstance(runtime, (tuple, list))
        or not 1 <= len(runtime) <= 64
        or any(type(item) is not int for item in runtime)
    ):
        raise ValueUnavailable("native_identity_unavailable")
    return hwnd, pid, tuple(runtime)


def is_uia_not_supported(raw: object) -> bool:
    """Accept only UI Automation's reserved NotSupported COM object."""
    if raw is None:
        return False
    try:
        from comtypes import IUnknown

        if not isinstance(raw, ctypes.POINTER(IUnknown)) or not raw:
            return False
        from uiautomation.uiautomation import _AutomationClient

        # Compare through UIA. An arbitrary VT_UNKNOWN is not the sentinel.
        answer = _AutomationClient.instance().IUIAutomation.CheckNotSupported(raw)
        return type(answer) in (int, bool) and answer == 1
    except Exception:
        return False


def pattern_presence(pattern: object) -> bool | None:
    """Interpret the typed COM output from a successful GetCurrentPattern."""
    if pattern is None:
        return False
    try:
        from comtypes import IUnknown

        if isinstance(pattern, ctypes.POINTER(IUnknown)):
            return bool(pattern)
    except Exception:
        pass
    return None


# These UIA node types can carry a caption or structural metadata. A type
# alone never establishes that its value pattern is absent.
_STRUCTURAL_TYPES = frozenset(
    {
        "AppBarControl",
        "ButtonControl",
        "CheckBoxControl",
        "DataGridControl",
        "DataItemControl",
        "GroupControl",
        "HeaderControl",
        "HeaderItemControl",
        "HyperlinkControl",
        "ImageControl",
        "ListControl",
        "ListItemControl",
        "MenuBarControl",
        "MenuControl",
        "MenuItemControl",
        "PaneControl",
        "ProgressBarControl",
        "RadioButtonControl",
        "ScrollBarControl",
        "SeparatorControl",
        "SplitButtonControl",
        "StatusBarControl",
        "TabControl",
        "TabItemControl",
        "TableControl",
        "TextControl",
        "ThumbControl",
        "TitleBarControl",
        "ToolBarControl",
        "ToolTipControl",
        "TreeControl",
        "TreeItemControl",
        "WindowControl",
    }
)


def _structure_evidence(
    control: Any, get_property: Callable[..., Any]
) -> StructureEvidence:
    if control.ControlTypeName not in _STRUCTURAL_TYPES:
        return StructureEvidence.OTHER_TYPE
    available = get_property(30043, 1)  # UIA_IsValuePatternAvailablePropertyId
    if available is not False:
        if not is_uia_not_supported(available):
            if available is True:
                return StructureEvidence.VALUE_PRESENT
            return StructureEvidence.VALUE_UNKNOWN
        # A successful null ValuePattern is absence. Errors and malformed
        # answers cannot authorize even a caption.
        present = pattern_presence(control.Element.GetCurrentPattern(10002))
        if present is True:
            return StructureEvidence.VALUE_PRESENT
        if present is not False:
            return StructureEvidence.VALUE_UNKNOWN
    # The capability/type lookup was a provider call: recheck sensitivity
    # immediately before allowing the caller's structural metadata access.
    status = get_property(IS_PASSWORD_PROPERTY, 1)
    if status is False or is_uia_not_supported(status):
        return StructureEvidence.NON_VALUE
    raise ValueUnavailable("password_or_password_status_unavailable")


def _require_non_sensitive(control: Any, *, structural: bool) -> None:
    stage = SensitivityStage.PROPERTY_QUERY
    structure = None
    edit = EditEvidence.UNAVAILABLE
    try:
        method = control.GetPropertyValueEx
        raw = method(IS_PASSWORD_PROPERTY, 1)
        if type(raw) is bool:
            if raw is False:
                return
            stage = SensitivityStage.PROVIDER_REFUSAL
        elif is_uia_not_supported(raw):
            stage = SensitivityStage.STRUCTURE_QUERY
            if structural:
                structure = _structure_evidence(control, method)
                if structure is StructureEvidence.NON_VALUE:
                    return
            stage = SensitivityStage.NATIVE_EDIT
            edit = _native_edit_evidence(control)
            if edit is EditEvidence.PLAIN:
                stage = SensitivityStage.RECHECK
                status = method(IS_PASSWORD_PROPERTY, 1)
                if status is False or is_uia_not_supported(status):
                    return
        else:
            stage = (
                SensitivityStage.MISSING_STATUS
                if raw is None
                else SensitivityStage.UNRECOGNIZED_STATUS
            )
    except Exception:
        pass
    error = ValueUnavailable("password_or_password_status_unavailable")
    error.census_stage = stage
    if stage is SensitivityStage.NATIVE_EDIT:
        error.structure_evidence = structure
        error.edit_evidence = edit
    raise error


def require_non_sensitive_value(control: Any) -> None:
    """Require affirmative non-sensitive evidence before any semantic value read."""
    _require_non_sensitive(control, structural=False)


def require_non_sensitive_structure(control: Any) -> None:
    """Allow proven non-value structural metadata; never grants a value read."""
    _require_non_sensitive(control, structural=True)


def observe_complete_value(
    control: Any,
    *,
    identity: Callable[[], str | None],
    require_editable: bool = False,
    native_reader: NativeTextReader | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> CompleteValue:
    """Observe exactly one stable value or return an explicit incomplete result.

    ``identity`` must re-read the caller's bound target scope (including actual
    focus for editable input). Returning None or a changed identity refuses.
    The helper separately re-reads UIA HWND/PID/RuntimeId and native ownership
    around every source read. It never upgrades either disagreeing source.
    """
    try:
        require_non_sensitive_value(control)
        deadline = clock() + 5.0
        binding = identity()
        if not isinstance(binding, str) or not 1 <= len(binding) <= 256:
            raise ValueUnavailable("bound_identity_unavailable")
        bound = _identity(control)
        reader = native_reader if native_reader is not None else Win32TextReader()
        owner = reader.owner(bound[0])
        if (
            owner.hwnd != bound[0]
            or owner.pid != bound[1]
            or not _positive_int(owner.thread)
        ):
            raise ValueUnavailable("native_owner_disagreement")

        def guard(*, scope: bool = False) -> None:
            """Recheck the bound control before the next provider access.

            Every call rechecks the deadline, the UIA HWND/PID/RuntimeId, the
            native owner and (last) the sensitive status. ``scope=True`` also
            re-reads the caller's bound target scope (``identity``), which for
            editable input means a strict census and a hit test: that runs
            before and after each whole source read and at the end, not
            between the property getters of one read. Running it around every
            getter made one value read cost dozens of ElementFromPoint calls,
            slow enough to time out and, on hosted Windows, enough to hit an
            access violation inside UI Automation.
            """
            if clock() >= deadline:
                raise ValueUnavailable("value_observation_deadline")
            if (
                (scope and identity() != binding)
                or _identity(control) != bound
                or reader.owner(bound[0]) != owner
            ):
                raise ValueUnavailable("value_identity_changed")
            if (
                require_editable
                and getattr(control, "ControlTypeName", None) != "EditControl"
            ):
                raise ValueUnavailable("not_editable_value_control")
            # This MUST be last: any preceding provider metadata/identity
            # getter can change the sensitive status before the next access.
            require_non_sensitive_value(control)

        def uia() -> str:
            # The previous source read ended with a scope check.
            guard()
            method = control.GetValuePattern
            guard()
            pattern = method()
            guard()
            read_only = getattr(pattern, "IsReadOnly", None)
            guard()
            if type(read_only) is not bool or (require_editable and read_only):
                raise ValueUnavailable("read_only_or_read_only_status_unavailable")
            value = getattr(pattern, "Value", None)
            guard()
            if not isinstance(value, str):
                raise ValueUnavailable("value_pattern_unavailable")
            if len(utf16_bytes(value)) // 2 > MAX_UTF16_UNITS:
                raise ValueUnavailable("value_exceeds_limit")
            if getattr(pattern, "IsReadOnly", None) is not read_only:
                raise ValueUnavailable("value_readability_changed")
            guard(scope=True)
            return value

        def native() -> NativeRead:
            # The binding read above, or the previous source read, ended with
            # a scope check: each source read is bracketed by two.
            guard()
            result = reader.read(owner, guard=guard)
            guard(scope=True)
            units = len(utf16_bytes(result.value)) // 2
            if not 0 <= result.extent <= MAX_UTF16_UNITS:
                raise ValueUnavailable("value_exceeds_limit")
            if (
                result.owner != owner
                or result.extent != result.copied
                or units != result.extent
            ):
                raise ValueUnavailable("native_extent_or_copy_incomplete")
            return result

        # Native extent is read first so oversized storage cannot be hidden by
        # a short provider prefix. Sources bracket one another twice.
        before = native()
        first = uia()
        after = native()
        second = uia()
        guard(scope=True)
        if before != after or first != second:
            raise ValueUnavailable("value_observation_changed")
        if utf16_bytes(first) != utf16_bytes(before.value):
            raise ValueUnavailable("provider_native_value_disagreement")
        proof = ValueProof(
            PROOF_SCHEMA,
            "uia-value+wm-gettext",
            owner.hwnd,
            owner.pid,
            owner.thread,
            before.extent,
            hashlib.sha256(utf16_bytes(first)).hexdigest(),
        )
        return CompleteValue(True, first, None, proof)
    except ValueUnavailable as exc:
        return CompleteValue(False, None, str(exc), None)
    except Exception:
        # COM/ctypes/provider errors never expose a partial value or a Name.
        return CompleteValue(False, None, "value_observation_unavailable", None)


@dataclass(frozen=True)
class UnverifiedValue:
    """A windowless, read-only control's UIA value, read twice. Never complete.

    A control drawn by its parent (a DataGridView cell or column header, a
    title bar) has no window of its own, so there is no second source to
    read it from: no ``WM_GETTEXT`` and no :class:`ValueProof`. This class
    carries what UI Automation says, read twice under the same identity
    guard and equal byte for byte. It is evidence that the provider's value
    did not change, never that the value is complete: a provider that
    truncates could hide a suffix that changes while both reads still agree.
    Only the approval form-state digest may use it, never masked, so OCR
    still reads the control's pixels. It is not read-back evidence, an edit
    baseline, or anything that yields VERIFIED, and it has no proof to pass
    :func:`valid_value_proof`.
    """

    value: str | None
    reason: str | None

    @property
    def complete(self) -> bool:
        """Always False: there is no independent second source."""
        return False

    @property
    def proof(self) -> None:
        """Always None: no :class:`ValueProof` exists for this read."""
        return None


_NO_ELEMENT = object()


_T = TypeVar("_T")


class _NotChecked:
    """What a provider read that raised hands back: nothing was read."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "NOT_CHECKED"


#: A probe that raised. It is never a value; every caller maps it to its own
#: refusal (None, not windowless, a fixed reason).
NOT_CHECKED = _NotChecked()


def probe(read: Callable[[], _T]) -> _T | _NotChecked:
    """Run one accessibility-provider read; any ``Exception`` is NOT_CHECKED.

    The agent runs from copied stdlib files, so it cannot import
    ``openadapt_flow.verdict.observe``; this is the same rule. A failure
    never becomes a default value here, and no exception text crosses it.
    """
    try:
        return read()
    except Exception:  # noqa: BLE001 - every provider failure is NOT_CHECKED
        return NOT_CHECKED


def has_no_native_window(control: Any) -> bool:
    """True only when UI Automation answers that the control has no window.

    Read from the raw element: uiautomation's ``NativeWindowHandle``
    property also answers 0 when the read itself fails, and a failed read
    must never make a windowed control look windowless. A COM null (None)
    or 0 is no window; an error or any other answer is not.
    """

    def read() -> bool:
        element: Any = getattr(control, "Element", _NO_ELEMENT)
        if element is _NO_ELEMENT:
            # Not a uiautomation Control (an in-process provider or a test
            # double): only an exact integer 0 counts.
            raw = control.NativeWindowHandle
            return type(raw) is int and raw == 0
        raw = element.CurrentNativeWindowHandle
        return raw is None or (type(raw) is int and raw == 0)

    return probe(read) is True


def _windowless_identity(
    control: Any, *, structural: bool
) -> tuple[int, tuple[int, ...]]:
    """The control's process and RuntimeId, re-read for every guard.

    A RuntimeId-bound read needs a real RuntimeId (1..64 integers). A
    structural read is for a control whose provider gives an empty RuntimeId
    (WinForms DataGridView cells and headers); it must stay exactly empty, so
    a control that has a RuntimeId never falls back to the structural path.
    """
    pid = control.ProcessId
    runtime = control.GetRuntimeId()
    if (
        not has_no_native_window(control)
        or not _positive_int(pid)
        or not isinstance(runtime, (tuple, list))
        or any(type(item) is not int for item in runtime)
        or (len(runtime) != 0 if structural else not 1 <= len(runtime) <= 64)
    ):
        raise ValueUnavailable("windowless_identity_unavailable")
    return pid, tuple(runtime)


def observe_uia_only_value(
    control: Any,
    *,
    identity: Callable[[], str | None],
    structural: bool = False,
    allow_editable: bool = False,
    clock: Callable[[], float] = time.monotonic,
) -> UnverifiedValue:
    """Read a windowless, read-only, non-password control's UIA value twice.

    The control must have no native window of its own (``NativeWindowHandle``
    exactly 0); a control with a window must prove its value through
    :func:`observe_complete_value` instead. The sensitivity guard runs
    first and is the last check before every provider access, exactly as for
    a complete read, so a password or unknown status refuses. The
    ValuePattern must say read-only before and after each read. Both reads
    are bracketed by the caller's bound scope (``identity``), re-read before
    and after each read, and must agree. ``structural`` is for a control with
    an empty RuntimeId: the caller's scope is then its structural path, and
    the RuntimeId must stay empty. ``allow_editable`` (only for a grid or
    list cell, a header or a title bar; the caller decides that scope) also
    accepts a ValuePattern that says editable, as long as the flag is the
    same at every check; it adds a value to the digest and never makes one
    complete. Anything else returns ``value=None`` with a fixed reason; no
    provider text or exception crosses this boundary.
    """
    result = probe(
        lambda: _read_uia_only_value(
            control,
            identity=identity,
            structural=structural,
            allow_editable=allow_editable,
            clock=clock,
        )
    )
    if isinstance(result, UnverifiedValue):
        return result
    # COM/ctypes/provider errors never expose a partial value or a Name.
    return UnverifiedValue(None, "value_observation_unavailable")


def _read_uia_only_value(
    control: Any,
    *,
    identity: Callable[[], str | None],
    structural: bool,
    allow_editable: bool,
    clock: Callable[[], float],
) -> UnverifiedValue:
    """:func:`observe_uia_only_value` without its provider-error boundary."""
    try:
        require_non_sensitive_value(control)
        deadline = clock() + 5.0
        binding = identity()
        if not isinstance(binding, str) or not 1 <= len(binding) <= 256:
            raise ValueUnavailable("bound_identity_unavailable")
        bound = _windowless_identity(control, structural=structural)

        def guard(*, scope: bool = False) -> None:
            if clock() >= deadline:
                raise ValueUnavailable("value_observation_deadline")
            if (scope and identity() != binding) or _windowless_identity(
                control, structural=structural
            ) != bound:
                raise ValueUnavailable("value_identity_changed")
            # This MUST be last, as in observe_complete_value.
            require_non_sensitive_value(control)

        def uia() -> str:
            # The bound scope is re-read before and after each value read.
            guard(scope=True)
            # uiautomation gives only some control classes GetValuePattern
            # (not HeaderControl or TitleBarControl); every control has the
            # generic GetPattern, which answers None when unsupported.
            method = getattr(control, "GetValuePattern", None)
            guard()
            if callable(method):
                pattern = method()
            else:
                pattern = control.GetPattern(VALUE_PATTERN_ID)
            guard()
            if pattern is None:
                raise ValueUnavailable("value_pattern_unavailable")
            read_only = getattr(pattern, "IsReadOnly", None)
            guard()
            if type(read_only) is not bool:
                raise ValueUnavailable("read_only_or_read_only_status_unavailable")
            if not read_only and not allow_editable:
                raise ValueUnavailable("value_not_read_only")
            if readability and readability[0] is not read_only:
                # The flag flipped between the two reads.
                raise ValueUnavailable("value_readability_changed")
            readability.append(read_only)
            value = getattr(pattern, "Value", None)
            guard()
            if not isinstance(value, str):
                raise ValueUnavailable("value_pattern_unavailable")
            if len(utf16_bytes(value)) // 2 > MAX_UTF16_UNITS:
                raise ValueUnavailable("value_exceeds_limit")
            if getattr(pattern, "IsReadOnly", None) is not read_only:
                raise ValueUnavailable("value_readability_changed")
            guard(scope=True)
            return value

        readability: list[bool] = []
        first = uia()
        second = uia()
        guard(scope=True)
        if utf16_bytes(first) != utf16_bytes(second):
            raise ValueUnavailable("value_observation_changed")
        return UnverifiedValue(first, None)
    except ValueUnavailable as exc:
        return UnverifiedValue(None, str(exc))


def valid_value_proof(value: str, proof: object) -> bool:
    """Strict shared wire validation; a legacy complete flag is insufficient."""
    if not isinstance(proof, dict) or set(proof) != set(
        ValueProof.__dataclass_fields__
    ):
        return False
    raw = utf16_bytes(value)
    return (
        proof["schema"] == PROOF_SCHEMA
        and proof["method"] == "uia-value+wm-gettext"
        and all(_positive_int(proof[key]) for key in ("hwnd", "pid", "thread"))
        and type(proof["utf16_units"]) is int
        and 0 <= proof["utf16_units"] <= MAX_UTF16_UNITS
        and proof["utf16_units"] == len(raw) // 2
        and proof["sha256_utf16le"] == hashlib.sha256(raw).hexdigest()
        and type(proof["native_reads"]) is int
        and proof["native_reads"] == 2
        and type(proof["uia_reads"]) is int
        and proof["uia_reads"] == 2
    )
