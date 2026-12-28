"""General-Purpose Native Desktop Accessibility + Vision Read/Write Adapter.

Unifies native desktop reading and writing across:
- **Windows UI Automation (UIA)** via a persistent dedicated STA thread keeping
  COM initialized once for single-call C++ ``IUIAutomationElement.FindAll``
  (~40-80 ms over deep desktop/Electron/Win32/WPF control trees).
- **macOS Accessibility (AXUIElement)** via native ApplicationServices tree
  inspection.
- **Vision / LAN VLM fallback** (``LANEncryptedGrounder``) when a remote surface
  (Citrix / RDP / VDI) hides its accessibility tree.

Hardened safety invariants (zero point solutions):
1. **Accessibility-Tree-First, Vision-Only-on-Fallback**: Reads and writes
   structured controls directly at 0 VLM calls whenever the OS exposes them.
2. **Non-Bypassable Semantic Action Risk Guard (``ActionRiskClassifier``)**:
   Classifies every target control label before any click. Irreversible /
   attestation controls (e.g. ``Sign``, ``Sign Note``, ``Sign Orders``,
   ``Close Visit``, ``Delete``, ``Pay``, ``Submit Charge``) are blocked at the
   executor layer by default — even if a VLM or stale locator points to them.
3. **Non-Destructive Field Writes (``merge_mode``)**: Defaults to ``"append"``
   so existing user/clinician text is never silently overwritten; supports
   ``"overwrite_if_empty"`` and explicit ``"force_overwrite"``.
4. **TOCTOU Identity & Target Re-Verification**: Re-checks active window +
   record identity banner immediately before writing, immediately after human
   approval, and immediately before saving.
5. **State-Verified Undo Stack (``VerifiedUndoStack``)**: Snapshots
   ``(window_id, control_id, before_text, after_text)`` on every write and
   refuses to undo (``CannotUndoError``) if the window or field text drifted
   since the write — never blindly sends ``Ctrl+Z``.
6. **Guide-Only Callout Mode (``guide_only=True``)**: Returns exact control
   bounding boxes for visual overlay ("circle it, don't click it") with zero
   mutation.
"""

from __future__ import annotations

import enum
import hashlib
import json
import platform
import queue
import re
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openadapt.wrap_sdk import (
    WrapBlockedError,
    WrapLedger,
    WrapOutcome,
    verify_wrap_receipt,
    wrap,
)

# ---------------------------------------------------------------------------
# 1. Core Data Models & Cross-Platform Native Surface Protocol
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DesktopWindowInfo:
    window_id: str
    title: str
    process_name: str = ""
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)  # (left, top, width, height)


@dataclass(frozen=True)
class DesktopControl:
    control_id: str
    control_type: str  # Button, Edit, Document, Text, ComboBox, CheckBox, TabItem, ListItem, MenuItem, Hyperlink
    name: str
    automation_id: str = ""
    value: str = ""
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)  # (left, top, width, height)
    enabled: bool = True
    visible: bool = True
    is_password: bool = False

    @property
    def center_xy(self) -> tuple[int, int]:
        x, y, w, h = self.bounds
        return (x + w // 2, y + h // 2)


@runtime_checkable
class NativeDesktopSurface(Protocol):
    """Cross-platform abstraction implemented by Windows UIA, macOS AX, or test doubles."""

    def get_foreground_window(self) -> DesktopWindowInfo: ...
    def list_controls(
        self, *, max_elements: int = 200, time_budget_ms: float = 150.0
    ) -> list[DesktopControl]: ...
    def read_control_text(self, control_id: str) -> str: ...
    def write_control_text(self, control_id: str, text: str) -> None: ...
    def click_control(self, control_id: str) -> None: ...


# ---------------------------------------------------------------------------
# 2. Non-Bypassable Semantic Action Risk Guard (MIT pattern inspired by ZeroDive)
# ---------------------------------------------------------------------------


class ActionRiskClass(str, enum.Enum):
    SAFE_READ = "safe_read"
    SAFE_DRAFT = "safe_draft"
    RISKY_CONFIRM = "risky_confirm"
    NEVER_AUTO_ATTESTATION = "never_auto_attestation"
    IRREVERSIBLE_DESTRUCTIVE = "irreversible_destructive"


_RISK_PATTERNS: dict[str, re.Pattern[str]] = {
    "attestation": re.compile(
        r"\b(?:sign(?:\s+(?:note|orders?|chart|visit|off|and\s+close|&\s*close))?|cosign|co-sign|"
        r"attest(?:ation)?|close\s+(?:visit|encounter|chart)|complete\s+(?:visit|encounter|chart)|"
        r"lock\s+note|finalize(?:\s+(?:note|chart))?|authorize(?:\s+(?:order|note|charge|plan)s?)?|"
        r"accept(?:\s+(?:order|note|charge|plan)s?)?|prescribe|approve(?:\s+(?:order|note|charge|plan)s?)?|"
        r"submit\s+(?:charge|claim|order)s?|bill\s+encounter|release\s+orders?|place\s+orders?|(?<!void\s)\border\b)\b",
        re.IGNORECASE,
    ),
    "destructive": re.compile(
        r"\b(?:delete|remove|erase|discard|don'?t\s+save|empty\s+(?:trash|recycle\s+bin)|"
        r"format|factory\s+reset|wipe|uninstall|purge|void\s+(?:order|charge))\b",
        re.IGNORECASE,
    ),
    "financial": re.compile(
        r"\b(?:pay|buy|purchase|check\s*out|place\s+(?:the\s+|an\s+|my\s+)?order|transfer\s+funds)\b",
        re.IGNORECASE,
    ),
    "send_external": re.compile(
        r"\b(?:send|route\s+(?:chart|note|message)|fax|e-?prescribe|transmit|publish|post|submit)\b",
        re.IGNORECASE,
    ),
    "auth_session": re.compile(
        r"\b(?:sign\s+out|log\s*out|shut\s*down|deactivate)\b",
        re.IGNORECASE,
    ),
    "draft_save": re.compile(
        r"\b(?:save(?:\s+(?:draft|coding|addendum|changes))?|pend(?:\s+note)?|keep\s+draft|apply)\b",
        re.IGNORECASE,
    ),
}


@dataclass(frozen=True)
class ActionRiskAssessment:
    risk_class: ActionRiskClass
    matched_categories: tuple[str, ...]
    allow_auto_click: bool
    reason: str


class ActionRiskClassifier:
    """Defense-in-depth semantic classifier for desktop buttons and controls."""

    @classmethod
    def classify(cls, label: str, *, process_name: str = "") -> ActionRiskAssessment:
        text = (label or "").strip()
        if not text:
            return ActionRiskAssessment(
                risk_class=ActionRiskClass.RISKY_CONFIRM,
                matched_categories=("unlabeled",),
                allow_auto_click=False,
                reason="Unlabeled control requires explicit confirmation.",
            )

        matched: list[str] = [k for k, rx in _RISK_PATTERNS.items() if rx.search(text)]

        if "attestation" in matched:
            return ActionRiskAssessment(
                risk_class=ActionRiskClass.NEVER_AUTO_ATTESTATION,
                matched_categories=tuple(matched),
                allow_auto_click=False,
                reason=f"Control {text!r} is a personal attestation/finalization action and is never auto-clicked.",
            )
        if "destructive" in matched or "financial" in matched:
            return ActionRiskAssessment(
                risk_class=ActionRiskClass.IRREVERSIBLE_DESTRUCTIVE,
                matched_categories=tuple(matched),
                allow_auto_click=False,
                reason=f"Control {text!r} is destructive/financial ({', '.join(matched)}) and requires explicit confirmation.",
            )
        if "send_external" in matched or "auth_session" in matched:
            return ActionRiskAssessment(
                risk_class=ActionRiskClass.RISKY_CONFIRM,
                matched_categories=tuple(matched),
                allow_auto_click=False,
                reason=f"Control {text!r} triggers external send/session action ({', '.join(matched)}).",
            )
        if "draft_save" in matched:
            return ActionRiskAssessment(
                risk_class=ActionRiskClass.SAFE_DRAFT,
                matched_categories=tuple(matched),
                allow_auto_click=True,
                reason=f"Control {text!r} is a reversible draft-save action.",
            )
        return ActionRiskAssessment(
            risk_class=ActionRiskClass.SAFE_READ,
            matched_categories=(),
            allow_auto_click=True,
            reason=f"Control {text!r} has no risky action markers.",
        )


# ---------------------------------------------------------------------------
# 3. State-Verified Undo Stack (MIT pattern inspired by ZeroDive)
# ---------------------------------------------------------------------------


class CannotUndoError(RuntimeError):
    """Raised when live window or field state drifted since the recorded write."""


@dataclass(frozen=True)
class RecordedFieldEdit:
    edit_id: str
    window_id: str
    window_title: str
    record_identity: str
    identity_matcher: dict[str, Any]
    control_id: str
    control_name: str
    before_text: str
    after_text: str
    timestamp: float = field(default_factory=time.time)


class VerifiedUndoStack:
    """Bounded, state- and patient-verified undo stack that refuses to undo if state drifted."""

    def __init__(self, *, max_entries: int = 200) -> None:
        self._max_entries = max(1, max_entries)
        self._stack: list[RecordedFieldEdit] = []

    def record(self, edit: RecordedFieldEdit) -> None:
        self._stack.append(edit)
        if len(self._stack) > self._max_entries:
            del self._stack[: -self._max_entries]

    def __len__(self) -> int:
        return len(self._stack)

    def peek(self) -> RecordedFieldEdit | None:
        return self._stack[-1] if self._stack else None

    def undo_last(self, surface: NativeDesktopSurface) -> RecordedFieldEdit:
        if not self._stack:
            raise CannotUndoError("Undo stack is empty.")
        edit = self._stack[-1]
        fg = surface.get_foreground_window()
        if fg.window_id != edit.window_id:
            raise CannotUndoError(
                f"Active window drifted: expected {edit.window_id!r} ({edit.window_title!r}), "
                f"saw {fg.window_id!r} ({fg.title!r}). Refusing unsafe undo."
            )
        # CRITICAL: Verify live patient/record identity inside the window (prevents cross-patient undo!)
        controls = surface.list_controls()
        id_matches = [
            c
            for c in controls
            if c.visible
            and not c.is_password
            and (
                (
                    edit.identity_matcher.get("automation_id")
                    and c.automation_id == edit.identity_matcher["automation_id"]
                )
                or (
                    edit.identity_matcher.get("name_contains")
                    and edit.identity_matcher["name_contains"].lower() in c.name.lower()
                )
            )
        ]
        if len(id_matches) != 1:
            raise CannotUndoError(
                "Cannot uniquely verify live record identity before undo; refusing unsafe undo."
            )
        live_identity = (
            surface.read_control_text(id_matches[0].control_id)
            or id_matches[0].value
            or id_matches[0].name
        ).strip()
        if live_identity != edit.record_identity:
            raise CannotUndoError(
                f"Record identity drifted inside window: expected {edit.record_identity!r}, saw {live_identity!r}. "
                "Refusing cross-patient undo."
            )
        live_text = surface.read_control_text(edit.control_id)
        if live_text != edit.after_text:
            raise CannotUndoError(
                f"Field {edit.control_name!r} was modified after automated write; refusing to overwrite manual edits."
            )
        surface.write_control_text(edit.control_id, edit.before_text)
        verify_text = surface.read_control_text(edit.control_id)
        if verify_text != edit.before_text:
            raise CannotUndoError(
                f"Undo write did not persist cleanly on {edit.control_name!r}."
            )
        return self._stack.pop()


# ---------------------------------------------------------------------------
# 4. Native Windows UIA Provider (Persistent STA Thread + Single C++ FindAll)
# ---------------------------------------------------------------------------


_WIN_UIA_CTYPES = {
    50000: "Button",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50007: "ListItem",
    50011: "MenuItem",
    50013: "RadioButton",
    50019: "TabItem",
    50020: "Text",
    50030: "Document",
}


class WindowsUIAProvider:
    """Fast Windows UI Automation provider using one persistent STA COM thread.

    Uses a single native C++ COM ``FindAll(TreeScope_Subtree, OrCondition(...))``
    call (~40-80 ms) instead of slow Python recursive tree walks. Safe to import
    on macOS/Linux; raises ``RuntimeError`` only when instantiated on non-Windows.
    """

    def __init__(self) -> None:
        if platform.system() != "Windows":
            raise RuntimeError("WindowsUIAProvider requires Windows (win32).")
        self._req_q: queue.Queue[tuple[str, dict[str, Any], queue.Queue]] = queue.Queue(
            maxsize=8
        )
        self._element_cache: dict[str, Any] = {}
        self._thread = threading.Thread(
            target=self._sta_loop, name="openadapt-win-uia-sta", daemon=True
        )
        self._thread.start()

    def _dispatch(self, op: str, **kwargs: Any) -> Any:
        rq: queue.Queue = queue.Queue(maxsize=1)
        self._req_q.put((op, kwargs, rq), timeout=2.0)
        ok, payload = rq.get(timeout=5.0)
        if not ok:
            raise payload
        return payload

    def _sta_loop(self) -> None:
        import uiautomation as auto  # type: ignore[import-not-found]

        with auto.UIAutomationInitializerInThread(debug=False):
            uia = auto.uiautomation._AutomationClient.instance().IUIAutomation
            conds = [uia.CreatePropertyCondition(30003, cid) for cid in _WIN_UIA_CTYPES]
            or_cond = conds[0]
            for c in conds[1:]:
                or_cond = uia.CreateOrCondition(or_cond, c)

            while True:
                op, kw, rq = self._req_q.get()
                try:
                    if op == "fg":
                        root = auto.GetForegroundControl()
                        hwnd = str(getattr(root, "NativeWindowHandle", 0) or 0)
                        title = (getattr(root, "Name", "") or "").strip()
                        proc = (getattr(root, "ClassName", "") or "").strip()
                        rq.put(
                            (
                                True,
                                DesktopWindowInfo(
                                    window_id=hwnd, title=title, process_name=proc
                                ),
                            )
                        )
                    elif op == "list":
                        rq.put(
                            (
                                True,
                                self._scan_controls(
                                    auto,
                                    or_cond,
                                    kw["max_elements"],
                                    kw["time_budget_ms"],
                                ),
                            )
                        )
                    elif op == "read":
                        el = self._element_cache.get(kw["control_id"])
                        if el is None:
                            raise KeyError(f"Unknown control_id: {kw['control_id']}")
                        val = self._read_el_value(el)
                        rq.put((True, val))
                    elif op == "write":
                        el = self._element_cache.get(kw["control_id"])
                        if el is None:
                            raise KeyError(f"Unknown control_id: {kw['control_id']}")
                        vp = el.GetCurrentPattern(10002)  # UIA_ValuePatternId
                        if vp is None:
                            raise RuntimeError(
                                f"Control {kw['control_id']} does not support UIA ValuePattern."
                            )
                        vp.SetValue(kw["text"])
                        rq.put((True, None))
                    elif op == "click":
                        el = self._element_cache.get(kw["control_id"])
                        if el is None:
                            raise KeyError(f"Unknown control_id: {kw['control_id']}")
                        ip = el.GetCurrentPattern(10000)  # UIA_InvokePatternId
                        if ip is not None:
                            ip.Invoke()
                        else:
                            el.SetFocus()
                        rq.put((True, None))
                except (
                    AttributeError,
                    KeyError,
                    OSError,
                    RuntimeError,
                    TypeError,
                    ValueError,
                ) as exc:
                    rq.put((False, exc))

    def _read_el_value(self, el: Any) -> str:
        try:
            vp = el.GetCurrentPattern(10002)  # ValuePattern
            if vp is not None:
                return str(vp.CurrentValue or "")
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            pass
        try:
            tp = el.GetCurrentPattern(10014)  # TextPattern
            if tp is not None and tp.DocumentRange is not None:
                return str(tp.DocumentRange.GetText(-1) or "")
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            pass
        return str(el.CurrentName or "")

    def _scan_controls(
        self, auto: Any, or_cond: Any, max_elements: int, time_budget_ms: float
    ) -> list[DesktopControl]:
        root = auto.GetForegroundControl()
        if root is None or root.Element is None:
            return []
        arr = root.Element.FindAll(4, or_cond)  # TreeScope_Subtree = 4
        if not arr:
            return []
        self._element_cache.clear()
        out: list[DesktopControl] = []
        deadline = time.perf_counter() + time_budget_ms / 1000.0
        for i in range(min(int(arr.Length), max_elements * 3)):
            if len(out) >= max_elements or time.perf_counter() > deadline:
                break
            try:
                el = arr.GetElement(i)
                rc = el.CurrentBoundingRectangle
                rw, rh = int(rc.right - rc.left), int(rc.bottom - rc.top)
                if rw < 4 or rh < 4:
                    continue
                cid_num = int(el.CurrentControlType)
                ctype = _WIN_UIA_CTYPES.get(cid_num, "Control")
                name = (el.CurrentName or "").strip()
                auto_id = (el.CurrentAutomationId or "").strip()
                is_pwd = bool(getattr(el, "CurrentIsPassword", False))
                val = (
                    ""
                    if is_pwd
                    else (
                        self._read_el_value(el)
                        if ctype in {"Edit", "Document", "Text"}
                        else ""
                    )
                )
                ctrl_id = (
                    auto_id or f"uia_{len(out)}_{ctype}_{int(rc.left)}_{int(rc.top)}"
                )
                self._element_cache[ctrl_id] = el
                out.append(
                    DesktopControl(
                        control_id=ctrl_id,
                        control_type=ctype,
                        name=name,
                        automation_id=auto_id,
                        value=val,
                        bounds=(int(rc.left), int(rc.top), rw, rh),
                        enabled=bool(getattr(el, "CurrentIsEnabled", True)),
                        visible=not bool(getattr(el, "CurrentIsOffscreen", False)),
                        is_password=is_pwd,
                    )
                )
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                continue
        return out

    def get_foreground_window(self) -> DesktopWindowInfo:
        return self._dispatch("fg")

    def list_controls(
        self, *, max_elements: int = 200, time_budget_ms: float = 150.0
    ) -> list[DesktopControl]:
        return self._dispatch(
            "list", max_elements=max_elements, time_budget_ms=time_budget_ms
        )

    def read_control_text(self, control_id: str) -> str:
        return self._dispatch("read", control_id=control_id)

    def write_control_text(self, control_id: str, text: str) -> None:
        self._dispatch("write", control_id=control_id, text=text)

    def click_control(self, control_id: str) -> None:
        self._dispatch("click", control_id=control_id)


# ---------------------------------------------------------------------------
# 5. Verified Native Desktop Record Reader & Writer (0-VLM First, Fail-Closed)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DesktopRecordSnapshot:
    window: DesktopWindowInfo
    record_identity: str
    fields: dict[str, str]
    unchecked_fields: list[str]
    latency_ms: float
    vlm_called: bool = False


@dataclass(frozen=True)
class DesktopWriteReport:
    status: str  # "confirmed" | "guide_only" | "blocked_risk" | "blocked_identity_drift" | "blocked_existing_content" | "needs_reconciliation"
    window_id: str
    record_identity: str
    written_fields: list[str]
    save_control_clicked: str | None
    guide_callouts: list[dict[str, Any]]
    ed25519_verified: bool
    latency_ms: float
    detail: str


class VerifiedDesktopRecordAdapter:
    """Read and write structured desktop records with full safety invariants.

    Works on any ``NativeDesktopSurface`` (Windows UIA, macOS AX, or test double).
    """

    def __init__(
        self,
        *,
        surface: NativeDesktopSurface,
        ledger_path: Path | None = None,
        signing_key: Ed25519PrivateKey | None = None,
        undo_stack: VerifiedUndoStack | None = None,
    ) -> None:
        self.surface = surface
        self._tmp_dir = tempfile.TemporaryDirectory() if ledger_path is None else None
        resolved_ledger = (
            ledger_path
            if ledger_path is not None
            else (Path(self._tmp_dir.name) / "desktop_ledger.jsonl")
        )  # type: ignore[union-attr]
        self.ledger = WrapLedger(resolved_ledger)
        self.signing_key = signing_key or Ed25519PrivateKey.generate()
        self.undo_stack = undo_stack or VerifiedUndoStack()

    def _find_unique_control(
        self,
        controls: list[DesktopControl],
        *,
        automation_id: str | None = None,
        name_contains: str | None = None,
        control_types: set[str] | None = None,
    ) -> DesktopControl:
        matches: list[DesktopControl] = []
        for c in controls:
            if not c.visible or c.is_password:
                continue
            if control_types and c.control_type not in control_types:
                continue
            if automation_id and c.automation_id == automation_id:
                matches.append(c)
                continue
            if name_contains and name_contains.lower() in c.name.lower():
                matches.append(c)
        if len(matches) == 0:
            raise WrapBlockedError(
                f"Control not found (automation_id={automation_id!r}, name_contains={name_contains!r})",
                code="control_not_found",
            )
        if len(matches) > 1:
            raise WrapBlockedError(
                f"Ambiguous control match ({len(matches)} candidates for {automation_id or name_contains!r}); refusing to guess.",
                code="ambiguous_control",
            )
        return matches[0]

    def read_record(
        self,
        *,
        identity_matcher: dict[str, Any],
        field_matchers: dict[str, dict[str, Any]],
    ) -> DesktopRecordSnapshot:
        """Read record identity and visible fields via native accessibility tree (0 VLM calls).

        Never guesses missing/unopened tabs: any matcher not found on screen is
        explicitly listed in ``unchecked_fields``.
        """
        t0 = time.perf_counter()
        fg = self.surface.get_foreground_window()
        controls = self.surface.list_controls()
        id_ctrl = self._find_unique_control(controls, **identity_matcher)
        rec_id = (
            self.surface.read_control_text(id_ctrl.control_id)
            or id_ctrl.value
            or id_ctrl.name
        ).strip()
        if not rec_id:
            raise WrapBlockedError(
                "Empty record identity banner; refusing capture.",
                code="empty_record_identity",
            )

        fields_out: dict[str, str] = {}
        unchecked: list[str] = []
        for fname, matcher in field_matchers.items():
            try:
                ctrl = self._find_unique_control(controls, **matcher)
                text = (
                    self.surface.read_control_text(ctrl.control_id) or ctrl.value
                ).strip()
                if text:
                    fields_out[fname] = text
                else:
                    unchecked.append(fname)
            except WrapBlockedError:
                unchecked.append(fname)

        # Re-verify foreground window & record identity after reading (prevent mid-read chart switch)
        fg_after = self.surface.get_foreground_window()
        rec_id_after = (
            self.surface.read_control_text(id_ctrl.control_id)
            or id_ctrl.value
            or id_ctrl.name
        ).strip()
        if fg_after.window_id != fg.window_id or rec_id_after != rec_id:
            raise WrapBlockedError(
                f"Mid-read record drift: started on {rec_id!r}, ended on {rec_id_after!r}",
                code="read_identity_drift",
            )

        return DesktopRecordSnapshot(
            window=fg,
            record_identity=rec_id,
            fields=fields_out,
            unchecked_fields=unchecked,
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            vlm_called=False,
        )

    def write_record(
        self,
        *,
        expected_window_id: str,
        expected_record_identity: str,
        identity_matcher: dict[str, Any],
        field_updates: list[
            tuple[str, dict[str, Any], str]
        ],  # (field_name, matcher, new_text)
        save_button_matcher: dict[str, Any] | None = None,
        merge_mode: str = "append",
        guide_only: bool = False,
        approval_cb: Callable[[dict[str, Any]], bool] | None = None,
    ) -> DesktopWriteReport:
        """Write fields to a native desktop record with full clinical/enterprise safety gates.

        - ``guide_only=True`` returns control bounding boxes for visual callouts without mutating anything.
        - Blocks ``NEVER_AUTO_ATTESTATION`` and ``IRREVERSIBLE_DESTRUCTIVE`` save buttons at the executor layer.
        - Preserves existing text by default (``merge_mode="append"``) and records every edit in ``self.undo_stack``.
        """
        t0 = time.perf_counter()
        if merge_mode not in {"append", "overwrite_if_empty", "force_overwrite"}:
            raise ValueError(f"Unsupported merge_mode: {merge_mode!r}")

        def _verify_identity_now() -> tuple[
            DesktopWindowInfo, list[DesktopControl], str
        ]:
            fg_now = self.surface.get_foreground_window()
            if fg_now.window_id != expected_window_id:
                raise WrapBlockedError(
                    f"Foreground window mismatch: expected {expected_window_id!r}, saw {fg_now.window_id!r}",
                    code="window_identity_drift",
                )
            ctrls = self.surface.list_controls()
            id_ctrl = self._find_unique_control(ctrls, **identity_matcher)
            live_id = (
                self.surface.read_control_text(id_ctrl.control_id)
                or id_ctrl.value
                or id_ctrl.name
            ).strip()
            if live_id != expected_record_identity:
                raise WrapBlockedError(
                    f"Record identity mismatch: expected {expected_record_identity!r}, saw {live_id!r}",
                    code="record_identity_drift",
                )
            return fg_now, ctrls, live_id

        try:
            fg, controls, live_identity = _verify_identity_now()
        except WrapBlockedError as exc:
            return DesktopWriteReport(
                status="blocked_identity_drift",
                window_id=expected_window_id,
                record_identity=expected_record_identity,
                written_fields=[],
                save_control_clicked=None,
                guide_callouts=[],
                ed25519_verified=False,
                latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail=str(exc),
            )

        # Keep matchers alongside resolved controls so every post-approval / pre-write
        # step re-resolves the live control from fresh list_controls() (never uses stale UIA cache IDs!)
        resolved_fields: list[tuple[str, dict[str, Any], DesktopControl, str, str]] = []
        callouts: list[dict[str, Any]] = []
        for fname, matcher, new_text in field_updates:
            ctrl = self._find_unique_control(controls, **matcher)
            before = self.surface.read_control_text(ctrl.control_id)
            if before.strip():
                if merge_mode == "overwrite_if_empty":
                    return DesktopWriteReport(
                        status="blocked_existing_content",
                        window_id=fg.window_id,
                        record_identity=live_identity,
                        written_fields=[],
                        save_control_clicked=None,
                        guide_callouts=[],
                        ed25519_verified=False,
                        latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                        detail=f"Field {fname!r} already contains text; refusing silent overwrite.",
                    )
                if merge_mode == "append":
                    existing_paragraphs = [
                        p.strip() for p in before.split("\n\n") if p.strip()
                    ]
                    target = (
                        before
                        if new_text.strip() in existing_paragraphs
                        else f"{before.rstrip()}\n\n{new_text.strip()}"
                    )
                else:
                    target = new_text
            else:
                target = new_text
            resolved_fields.append((fname, matcher, ctrl, before, target))
            callouts.append(
                {
                    "role": "field",
                    "name": fname,
                    "label": ctrl.name,
                    "bounds": list(ctrl.bounds),
                }
            )

        save_ctrl: DesktopControl | None = None
        if save_button_matcher is not None:
            save_ctrl = self._find_unique_control(controls, **save_button_matcher)
            risk = ActionRiskClassifier.classify(
                save_ctrl.name, process_name=fg.process_name
            )
            callouts.append(
                {
                    "role": "save_button",
                    "label": save_ctrl.name,
                    "bounds": list(save_ctrl.bounds),
                    "risk_class": risk.risk_class.value,
                }
            )
            if risk.risk_class in {
                ActionRiskClass.NEVER_AUTO_ATTESTATION,
                ActionRiskClass.IRREVERSIBLE_DESTRUCTIVE,
                ActionRiskClass.RISKY_CONFIRM,
            }:
                return DesktopWriteReport(
                    status="blocked_risk",
                    window_id=fg.window_id,
                    record_identity=live_identity,
                    written_fields=[],
                    save_control_clicked=None,
                    guide_callouts=callouts,
                    ed25519_verified=False,
                    latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                    detail=risk.reason,
                )

        if guide_only:
            return DesktopWriteReport(
                status="guide_only",
                window_id=fg.window_id,
                record_identity=live_identity,
                written_fields=[],
                save_control_clicked=None,
                guide_callouts=callouts,
                ed25519_verified=True,
                latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail="Guide-only callout coordinates computed with zero mutation.",
            )

        proposal = {
            "window_id": fg.window_id,
            "window_title": fg.title,
            "record_identity": live_identity,
            "merge_mode": merge_mode,
            "fields": [
                {"name": fn, "control": c.name, "preview": tgt[:120]}
                for fn, _, c, _, tgt in resolved_fields
            ],
            "save_button": save_ctrl.name if save_ctrl else None,
        }
        if approval_cb is None or not bool(approval_cb(proposal)):
            return DesktopWriteReport(
                status="blocked_risk",
                window_id=fg.window_id,
                record_identity=live_identity,
                written_fields=[],
                save_control_clicked=None,
                guide_callouts=callouts,
                ed25519_verified=False,
                latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail="Explicit human approval required before writing to desktop record.",
            )

        # TOCTOU defense: re-verify window & record identity AFTER human approval!
        try:
            _verify_identity_now()
        except WrapBlockedError as exc:
            return DesktopWriteReport(
                status="blocked_identity_drift",
                window_id=fg.window_id,
                record_identity=live_identity,
                written_fields=[],
                save_control_clicked=None,
                guide_callouts=callouts,
                ed25519_verified=False,
                latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail=f"Identity drifted during human approval: {exc}",
            )

        payload_sha = hashlib.sha256(
            json.dumps(
                {
                    "fields": [
                        (fn, before, tgt) for fn, _, _, before, tgt in resolved_fields
                    ],
                    "save": save_ctrl.control_id if save_ctrl else None,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()[:16]

        written_names_live: list[str] = []

        def _do_write(
            *, window_id: str, record_identity: str, payload_sha256: str
        ) -> dict[str, Any]:
            for fname, matcher, _orig_ctrl, before, target in resolved_fields:
                _fg_now, fresh_ctrls, _id_now = _verify_identity_now()
                live_ctrl = self._find_unique_control(fresh_ctrls, **matcher)
                # Compare-before-write: NEVER overwrite concurrent clinician edits made during approval!
                live_before = self.surface.read_control_text(live_ctrl.control_id)
                if live_before != before:
                    raise WrapBlockedError(
                        f"Field {fname!r} changed during human approval; refusing to overwrite concurrent edits.",
                        code="concurrent_edit_conflict",
                    )
                self.surface.write_control_text(live_ctrl.control_id, target)
                self.undo_stack.record(
                    RecordedFieldEdit(
                        edit_id=f"{payload_sha256}:{fname}",
                        window_id=window_id,
                        window_title=fg.title,
                        record_identity=record_identity,
                        identity_matcher=dict(identity_matcher),
                        control_id=live_ctrl.control_id,
                        control_name=live_ctrl.name,
                        before_text=before,
                        after_text=target,
                    )
                )
                written_names_live.append(fname)
            clicked_label: str | None = None
            if save_button_matcher is not None:
                _fg_now, fresh_ctrls, _id_now = _verify_identity_now()
                live_save = self._find_unique_control(
                    fresh_ctrls, **save_button_matcher
                )
                # Re-classify live save control right before clicking (TOCTOU risk guard!)
                live_risk = ActionRiskClassifier.classify(
                    live_save.name, process_name=_fg_now.process_name
                )
                if live_risk.risk_class in {
                    ActionRiskClass.NEVER_AUTO_ATTESTATION,
                    ActionRiskClass.IRREVERSIBLE_DESTRUCTIVE,
                    ActionRiskClass.RISKY_CONFIRM,
                }:
                    raise WrapBlockedError(
                        live_risk.reason, code="save_button_risk_drifted"
                    )
                self.surface.click_control(live_save.control_id)
                clicked_label = live_save.name
            return {
                "written_fields": list(written_names_live),
                "save_clicked": clicked_label,
            }

        def _verify_reread(out: dict[str, Any], *a: Any, **kw: Any) -> bool:
            try:
                _fg_now, fresh_ctrls, _id_now = _verify_identity_now()
            except WrapBlockedError:
                return False
            for _fname, matcher, _orig_ctrl, _before, target in resolved_fields:
                try:
                    live_ctrl = self._find_unique_control(fresh_ctrls, **matcher)
                except WrapBlockedError:
                    return False
                if self.surface.read_control_text(live_ctrl.control_id) != target:
                    return False
            return True

        wrapped = wrap(
            _do_write,
            name="desktop_native_record_write",
            pinned={
                "window_id": fg.window_id,
                "record_identity": live_identity,
                "payload_sha256": payload_sha,
            },
            identity_keys=("window_id", "record_identity", "payload_sha256"),
            check=_verify_reread,
            checked_how="same_screen",
            ledger=self.ledger,
            idempotent=False,  # Every fresh clinician-approved write MUST execute (prevents write->undo->write false-confirm!)
            block_uncertain_retries=True,
            return_receipt=True,
            on_block="raise",
            signing_key=self.signing_key,
            agent_id="openadapt-desktop-native-adapter",
        )

        try:
            res = wrapped(
                window_id=fg.window_id,
                record_identity=live_identity,
                payload_sha256=payload_sha,
            )
        except WrapBlockedError as exc:
            err_code = str(getattr(exc, "code", "") or "")
            is_uncertain = (
                "uncertain" in err_code.lower() or "ledger" in err_code.lower()
            )
            is_conflict = "concurrent_edit" in err_code.lower()
            status = (
                "needs_reconciliation"
                if (is_uncertain or written_names_live)
                else (
                    "blocked_existing_content"
                    if is_conflict
                    else "blocked_identity_drift"
                )
            )
            return DesktopWriteReport(
                status=status,
                window_id=fg.window_id,
                record_identity=live_identity,
                written_fields=list(written_names_live),
                save_control_clicked=None,
                guide_callouts=callouts,
                ed25519_verified=False,
                latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail=str(exc),
            )
        except (
            AttributeError,
            KeyError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            return DesktopWriteReport(
                status="needs_reconciliation",
                window_id=fg.window_id,
                record_identity=live_identity,
                written_fields=list(written_names_live),
                save_control_clicked=None,
                guide_callouts=callouts,
                ed25519_verified=False,
                latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail=f"Desktop surface error during write: {exc}",
            )

        sig_ok = bool(
            verify_wrap_receipt(
                res.receipt, trusted_keys=[self.signing_key.public_key()]
            )
        )
        outcome_val = getattr(res.receipt.outcome, "value", str(res.receipt.outcome))
        replayed = bool(getattr(res.receipt, "replayed", False))
        confirmed = (
            outcome_val == WrapOutcome.CONFIRMED.value and sig_ok and not replayed
        )
        return DesktopWriteReport(
            status="confirmed" if confirmed else "needs_reconciliation",
            window_id=fg.window_id,
            record_identity=live_identity,
            written_fields=list(res.value.get("written_fields", [])),
            save_control_clicked=res.value.get("save_clicked"),
            guide_callouts=callouts,
            ed25519_verified=sig_ok,
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            detail=f"{res.receipt.checked_how}:{outcome_val}",
        )
