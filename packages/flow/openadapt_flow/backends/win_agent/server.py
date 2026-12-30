"""In-guest Windows agent server (WAA-contract HTTP shim, session 1).

Runs INSIDE the Windows VM's *interactive* desktop session and exposes exactly
the endpoints ``openadapt_flow.backends.windows_backend.WindowsBackend`` calls,
matching the Windows Agent Arena Flask contract (the WAADirect pattern):

    GET  /screenshot        -> raw PNG bytes of the desktop (Content-Type
                               image/png; NOT base64 JSON)
    POST /context/identity  -> PHI-free foreground-app + logon-session identity
    POST /input             -> bounded physical input operations (typed JSON)
    POST /input/guarded     -> frame/context/focus check + bounded input in one
                               serialized request
    POST /uia/locator-at    -> stable UIA locator at a demonstrated point
    POST /uia/element-identity-at -> role, name, AutomationId, window path and
                               process of the element at a point
    POST /uia/authoring-tree -> the foreground app's controls, each with its
                               element-identity-at identity
    POST /uia/text-at-point -> structured row text for identity verification
    POST /uia/identity-candidates-at -> rows that read the same as that row
    POST /uia/find          -> zero / unique / ambiguous exact candidates
    POST /uia/act           -> unique native UIA action + delivery receipt
    POST /uia/read          -> complete native value of one unique control,
                               with non-authorizing text/row previews separate
    POST /execute_windows   -> legacy WAA-shaped input commands, DISABLED by
                               default (``--allow-legacy-commands``). Commands
                               are parsed into an allow-listed set of
                               ``pyautogui`` input calls with literal
                               arguments; nothing is ever exec()'d.
    GET  /health            -> ``{"status": "ok", ...}`` liveness + which
                               desktop session the process is attached to.

Why a separate in-session server at all (the session-0 problem)
---------------------------------------------------------------
``prlctl exec`` (and any Windows service) runs as ``NT AUTHORITY\\SYSTEM`` in
session 0, which is isolated from the logged-on user's desktop. An mss/BitBlt
screenshot there captures a blank/non-existent desktop and pyautogui SendInput
goes nowhere -- the automation silently drives the wrong desktop. This server
MUST therefore run in the interactive console session (session 1). The
canonical way to start it from SYSTEM is the ``session1_launch.py`` launcher
(WTSQueryUserToken -> CreateProcessAsUserW with ``lpDesktop=winsta0\\default``);
for an unattended VM the ``run_agent.bat`` + logon scheduled-task recipe in this
package's ``README.md`` starts it in-session at user logon.

Hardening (vs the original ``scripts/desktop/waa_shim.py``)
-----------------------------------------------------------
* **Typed actions by default, and no remote code execution at all.**
  Production observation and actuation use a bounded JSON schema. The legacy
  ``/execute_windows`` compatibility route is off unless an operator enables
  it, and even then it only parses the WAA command shape into allow-listed
  ``pyautogui`` input calls (see ``parse_legacy_command``); arbitrary Python is
  refused with HTTP 400.
* **Loopback by default.** The default bind is ``127.0.0.1``. Exposing the
  agent on the guest LAN interface is an explicit opt-in.
* **Bearer token, required off loopback.** The PHI at-rest audit flagged this
  shim as unauthenticated. When a token is configured (``--token`` or the
  ``OAFLOW_AGENT_TOKEN`` env var) every input, observation and
  ``/execute_windows`` request must carry ``Authorization: Bearer <token>`` or
  is rejected 401. The comparison is constant-time. Binding any non-loopback
  address without a token is refused at startup. ``/health`` stays unauthenticated (liveness only,
  no desktop bytes, no input).
* **TLS in transit (encryption + pinned server identity).** The channel carries
  PHI (screenshots of the patient chart, the commands that read/write it), so
  the 2026 HIPAA Security Rule requires it be encrypted. When a cert/key pair is
  configured (``--certfile`` / ``--keyfile``, provisioned per run by the control
  plane) the listener serves **HTTPS**; the client pins the certificate's
  SHA-256 fingerprint (see ``tls.py`` for the trust model). Encryption and
  token-auth are independent factors -- ``--token`` is still required to expose
  the channel off loopback. Cert minting lives on the control plane
  (``cryptography``); the guest needs only stdlib ``ssl`` to wrap its socket.

Self-contained by construction
------------------------------
Only the Python standard library is imported at module load (no Flask), so the
guest needs no third-party web framework and CI on macOS/Linux imports this
module freely. The heavy, Windows-only pieces (mss/Pillow for the screenshot,
pyautogui/uiautomation used by the input handlers) import LAZILY inside the
request handlers, and the desktop grabber is injectable so tests exercise the
full HTTP roundtrip with a fake frame.
"""

from __future__ import annotations

import argparse
import ast
import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable, Optional, TypeVar

# PNG magic used to validate/return frames.
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# Env var the token is read from when ``--token`` is not passed (keeps the
# secret off the process command line / argv where feasible).
TOKEN_ENV_VAR = "OAFLOW_AGENT_TOKEN"

# Env vars the TLS cert/key paths are read from when the flags are not passed.
CERTFILE_ENV_VAR = "OAFLOW_AGENT_CERTFILE"
KEYFILE_ENV_VAR = "OAFLOW_AGENT_KEYFILE"

GrabFn = Callable[[], bytes]
InputFn = Callable[[dict[str, Any]], dict[str, Any]]
UiaFn = Callable[[str, dict[str, Any]], dict[str, Any]]
ContextFn = Callable[[], dict[str, Any]]

_MAX_BODY_BYTES = 1_048_576
_MAX_TEXT_CHARS = 65_536
_MAX_UIA_NODES = 5_000
_MAX_UIA_CANDIDATES = 16
_MAX_UIA_DEPTH = 24
#: Elements one ``/uia/tree`` observation returns at most.
_MAX_TREE_NODES = 400
# An Invoke that has not returned after this long (a click handler showing a
# modal dialog, or an app that is not answering) is an uncertain delivery.
_INVOKE_RETURN_S = 2.0
_INVOKE_START_S = 15.0

_ROLE_TO_CONTROL = {
    "button": "ButtonControl",
    "link": "HyperlinkControl",
    "menuitem": "MenuItemControl",
    "tab": "TabItemControl",
    "listitem": "ListItemControl",
    "checkbox": "CheckBoxControl",
    "radio": "RadioButtonControl",
    "textbox": "EditControl",
}
_CONTROL_TO_ROLE = {value: key for key, value in _ROLE_TO_CONTROL.items()}
_ACTIONABLE_TYPES = frozenset(
    {
        *_CONTROL_TO_ROLE,
        "SplitButtonControl",
    }
)


class AgentRequestError(ValueError):
    """A bounded typed request was invalid or safely refused."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _exact_object(
    value: object,
    *,
    required: frozenset[str] = frozenset(),
    optional: frozenset[str] = frozenset(),
    label: str = "request",
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AgentRequestError(400, "invalid_schema", f"{label} must be an object")
    keys = set(value)
    missing = required - keys
    unknown = keys - required - optional
    if missing or unknown:
        raise AgentRequestError(
            400,
            "invalid_schema",
            f"{label} has missing={sorted(missing)} unknown={sorted(unknown)}",
        )
    return value


def _bounded_int(value: object, label: str, *, limit: int = 1_000_000) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or abs(value) > limit:
        raise AgentRequestError(
            400, "invalid_schema", f"{label} must be a bounded integer"
        )
    return value


# -- legacy WAA command interpreter (no exec) -----------------------------------
#
# ``/execute_windows`` used to ``exec()`` whatever Python the client sent. It now
# accepts only the closed WAA-shaped vocabulary that ``WindowsBackend``'s legacy
# path emits -- ``import pyautogui`` plus ``pyautogui.<input>(<literals>)`` calls
# -- parsed with ``ast`` and dispatched to a fixed table. Nothing the client sends
# is compiled or executed, so the route grants no capability beyond the typed
# ``/input`` route (pointer and keyboard input on the session-1 desktop).

_LEGACY_PYAUTOGUI_CALLS = frozenset(
    {
        "click",
        "doubleClick",
        "tripleClick",
        "rightClick",
        "middleClick",
        "moveTo",
        "dragTo",
        "mouseDown",
        "mouseUp",
        "scroll",
        "hscroll",
        "write",
        "typewrite",
        "press",
        "hotkey",
        "keyDown",
        "keyUp",
    }
)
_LEGACY_KEYWORDS = frozenset(
    {"x", "y", "clicks", "interval", "button", "duration", "presses"}
)
_MAX_LEGACY_COMMAND_CHARS = 16_384
_MAX_LEGACY_CALLS = 64
_MAX_LEGACY_ARGS = 16

LegacyCall = tuple[str, tuple[Any, ...], dict[str, Any]]
LegacyFn = Callable[[list[LegacyCall]], dict[str, Any]]


def _unsupported_legacy(message: str) -> AgentRequestError:
    return AgentRequestError(400, "unsupported_legacy_command", message)


def _legacy_literal(node: ast.expr) -> Any:
    """Return a literal argument value, refusing anything that is not one."""
    if isinstance(node, ast.Starred):
        raise _unsupported_legacy("starred arguments are not allowed")
    try:
        value = ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        raise _unsupported_legacy("arguments must be literals") from None
    items = value if isinstance(value, (list, tuple)) else (value,)
    if len(items) > _MAX_LEGACY_ARGS:
        raise _unsupported_legacy("literal sequence too long")
    for item in items:
        if item is None or isinstance(item, bool):
            continue
        if isinstance(item, int):
            if abs(item) > 1_000_000:
                raise _unsupported_legacy("integer argument out of range")
            continue
        if isinstance(item, float):
            if not (abs(item) <= 1_000_000.0):  # also rejects NaN
                raise _unsupported_legacy("float argument out of range")
            continue
        if isinstance(item, str):
            if len(item) > _MAX_TEXT_CHARS:
                raise _unsupported_legacy("string argument too long")
            continue
        raise _unsupported_legacy(f"argument type {type(item).__name__} is not allowed")
    return value


def parse_legacy_command(command: str) -> list[LegacyCall]:
    """Parse a legacy ``/execute_windows`` command into allowed input calls.

    Accepted statements are ``import pyautogui`` and expression statements of
    the form ``pyautogui.<name>(<literal>, ..., <kw>=<literal>)`` with ``name``
    in a fixed input vocabulary. Every other construct -- other imports, names,
    attribute chains, subscripts, operators, assignments, control flow,
    ``**kwargs`` -- is refused with ``AgentRequestError`` (400). The command is
    only parsed; it is never compiled to bytecode or executed.
    """
    if len(command) > _MAX_LEGACY_COMMAND_CHARS:
        raise AgentRequestError(
            413, "legacy_command_too_large", "legacy command is too large"
        )
    try:
        tree = ast.parse(command, mode="exec")
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        raise _unsupported_legacy("command is not a parseable statement list") from None
    calls: list[LegacyCall] = []
    for index, stmt in enumerate(tree.body):
        if isinstance(stmt, ast.Import):
            if [(alias.name, alias.asname) for alias in stmt.names] == [
                ("pyautogui", None)
            ]:
                continue
            raise _unsupported_legacy(f"statement {index}: only 'import pyautogui'")
        call = stmt.value if isinstance(stmt, ast.Expr) else None
        if not isinstance(call, ast.Call):
            raise _unsupported_legacy(
                f"statement {index}: only pyautogui input calls are allowed"
            )
        func = call.func
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "pyautogui"
            and func.attr in _LEGACY_PYAUTOGUI_CALLS
        ):
            raise _unsupported_legacy(
                f"statement {index}: only pyautogui input calls are allowed"
            )
        if len(call.args) + len(call.keywords) > _MAX_LEGACY_ARGS:
            raise _unsupported_legacy(f"statement {index}: too many arguments")
        args = tuple(_legacy_literal(arg) for arg in call.args)
        kwargs: dict[str, Any] = {}
        for keyword in call.keywords:
            if keyword.arg is None or keyword.arg not in _LEGACY_KEYWORDS:
                raise _unsupported_legacy(
                    f"statement {index}: keyword {keyword.arg!r} is not allowed"
                )
            kwargs[keyword.arg] = _legacy_literal(keyword.value)
        calls.append((func.attr, args, kwargs))
    if not calls:
        raise _unsupported_legacy("command contains no pyautogui input call")
    if len(calls) > _MAX_LEGACY_CALLS:
        raise _unsupported_legacy("command contains too many calls")
    return calls


def _perform_legacy_calls(calls: list[LegacyCall]) -> dict[str, Any]:
    """Dispatch parsed legacy calls to pyautogui's fixed input functions."""
    import pyautogui  # noqa: PLC0415 - Windows guest only

    # The compiled replay legitimately drives the cursor into screen corners.
    pyautogui.FAILSAFE = False
    for name, args, kwargs in calls:
        if name not in _LEGACY_PYAUTOGUI_CALLS:  # parse_legacy_command guarantees
            raise AgentRequestError(400, "unsupported_legacy_command", name)
        getattr(pyautogui, name)(*args, **kwargs)
    return {"status": "ok", "output": "", "calls": len(calls)}


def _delivery_receipt(
    operation: str,
    *,
    native: bool,
    target_fingerprint: Optional[str] = None,
) -> dict[str, Any]:
    """Receipt for input delivery only -- never an outcome assertion."""
    return {
        "status": "delivered",
        "receipt_id": secrets.token_hex(12),
        "operation": operation,
        "native": native,
        "target_fingerprint": target_fingerprint,
        "delivered_at": datetime.now(timezone.utc).isoformat(),
        "outcome_verified": False,
    }


def _prepare_keyboard_input(data: dict[str, Any]) -> None:
    """Prepare Unicode paste before the final leased frame/context checks."""
    text = data.get("text")
    if (
        data.get("action") != "type_text"
        or not isinstance(text, str)
        or not text
        or text.isascii()
    ):
        return
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    command = (
        "Set-Clipboard -Value ([Text.Encoding]::UTF8.GetString("
        f"[Convert]::FromBase64String('{encoded}')))"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", command],
        capture_output=True,
        timeout=10,
        creationflags=0x08000000,
    )
    if result.returncode != 0:
        raise RuntimeError("Unicode keyboard preparation failed")


def _guarded_key_chord(gui: Any, keys: list[str], guard: Any) -> None:
    """Guard each physical edge; release held keys after uncertain delivery.

    A key can intentionally move focus. A changed target then makes delivery
    uncertain, including after the final edge; it never authorizes a retry.
    Cleanup emits releases only, even when the live target cannot be read.
    """
    held: list[str] = []
    try:
        for key in keys:
            guard()
            # A throwing native call might already have sent its edge.
            held.append(key)
            gui.keyDown(key, _pause=False)
            guard()
        for key in reversed(keys):
            guard()
            gui.keyUp(key, _pause=False)
            held.pop()
            guard()
    finally:
        for key in reversed(held):
            try:
                gui.keyUp(key, _pause=False)
            except Exception:  # noqa: BLE001 - preserve the original uncertainty
                pass


#: The foreground window (hwnd, pid) right after the last physical click:
#: unguarded typing must start in that window, never in whatever came to the
#: front after it. None until a click is delivered.
_INPUT_TARGET: dict[str, Optional[tuple[int, int]]] = {"window": None}

#: Stands for an app that was acted on but could not be identified. No window
#: belongs to process 0, so it never matches the app in front.
_UNKNOWN_PROCESS = 0

#: The process that owns the window last clicked, dragged from or acted on:
#: unguarded key presses must go to that app. None before the first action and
#: after a chord that switches apps; ``_UNKNOWN_PROCESS`` refuses every key.
_KEY_TARGET: dict[str, Optional[int]] = {"process": None}

_WINDOWS_KEYS = frozenset({"win", "winleft", "winright"})
_ALT_KEYS = frozenset({"alt", "altleft", "altright"})
_MODIFIER_KEYS = _ALT_KEYS | {
    "ctrl",
    "ctrlleft",
    "ctrlright",
    "shift",
    "shiftleft",
    "shiftright",
}


def _switches_window(keys: list[str]) -> bool:
    """Whether Windows itself takes this chord, to change the window in front.

    Keys go down in order, so only modifiers may come before the Windows key
    or before Alt's Tab or Esc: any other key would reach the app in front.
    """
    for index, key in enumerate(keys):
        if key in _WINDOWS_KEYS:
            return True
        if key not in _MODIFIER_KEYS:
            return key in {"tab", "esc", "escape"} and not _ALT_KEYS.isdisjoint(
                keys[:index]
            )
    return False


def _process_at(x: int, y: int) -> int:
    """The process that owns the window under a point, or ``_UNKNOWN_PROCESS``.

    Read before the pointer acts: the app in front afterwards can be another
    one that came up meanwhile, or the clicked app may not be in front yet.
    """
    try:
        user32 = _user32_factory()
        under = user32.window_from_point(x, y)
        root = (user32.ancestor(under, _GA_ROOT) or under) if under else 0
        return int(user32.pid_of(root)) if root else _UNKNOWN_PROCESS
    except Exception:  # noqa: BLE001 - an unreadable window is an unknown app
        return _UNKNOWN_PROCESS


def _require_key_target() -> None:
    """Refuse a key press when another app is in front of the last target (#2809).

    Only the process is compared: Enter often belongs to a dialog that the
    same app has just opened, and that dialog is a different window.
    """
    target = _KEY_TARGET["process"]
    if target is None:
        return
    foreground = _foreground_process_id()
    if target == _UNKNOWN_PROCESS or foreground is None:
        raise AgentRequestError(
            503,
            "input_focus_unavailable",
            "cannot tell whether the app last acted on is in front; no key was sent",
        )
    if foreground != target:
        raise AgentRequestError(
            409,
            "input_focus_not_target",
            "the foreground app is not the one last acted on; no key was sent",
        )


def _perform_input(
    payload: dict[str, Any],
    *,
    keyboard_guard: Any = None,
    clipboard_prepared: bool = False,
) -> dict[str, Any]:
    """Execute one bounded physical-input request in the interactive session."""
    data = _exact_object(
        payload,
        required=frozenset({"action"}),
        optional=frozenset(
            {
                "x",
                "y",
                "double",
                "button",
                "end_x",
                "end_y",
                "text",
                "interval_s",
                "keys",
                "horizontal_notches",
                "vertical_notches",
            }
        ),
        label="input request",
    )
    action = data["action"]
    if action not in {"click", "drag", "type_text", "press", "scroll"}:
        raise AgentRequestError(400, "unsupported_action", "unsupported input action")

    if action == "click":
        expected = {"action", "x", "y", "double", "button"}
        if set(data) - expected or not {"x", "y"}.issubset(data):
            raise AgentRequestError(400, "invalid_schema", "invalid click fields")
        x = _bounded_int(data["x"], "x")
        y = _bounded_int(data["y"], "y")
        double = data.get("double", False)
        if not isinstance(double, bool):
            raise AgentRequestError(400, "invalid_schema", "double must be boolean")
        button = data.get("button", "left")
        if button not in {"left", "right"}:
            raise AgentRequestError(
                400, "invalid_schema", "button must be left or right"
            )
        if double and button != "left":
            raise AgentRequestError(
                400, "invalid_schema", "double right click is unsupported"
            )
        import pyautogui  # noqa: PLC0415 - Windows-only, lazy by design

        pyautogui.FAILSAFE = False
        _KEY_TARGET["process"] = _process_at(x, y)
        if double:
            pyautogui.doubleClick(x, y, button=button)
        else:
            pyautogui.click(x, y, button=button)
        # The window this click focused is where the next typing belongs.
        _INPUT_TARGET["window"] = _foreground_window_identity()
        return _delivery_receipt(
            "physical_double_click"
            if double
            else ("physical_right_click" if button == "right" else "physical_click"),
            native=False,
        )

    if action == "drag":
        if set(data) != {"action", "x", "y", "end_x", "end_y"}:
            raise AgentRequestError(400, "invalid_schema", "invalid drag fields")
        x = _bounded_int(data["x"], "x")
        y = _bounded_int(data["y"], "y")
        end_x = _bounded_int(data["end_x"], "end_x")
        end_y = _bounded_int(data["end_y"], "end_y")
        import pyautogui  # noqa: PLC0415 - Windows-only, lazy by design

        pyautogui.FAILSAFE = False
        # The button goes down in the start window, which is what activates it.
        _KEY_TARGET["process"] = _process_at(x, y)
        down_sent = False
        try:
            pyautogui.moveTo(x, y)
            pyautogui.mouseDown(button="left")
            down_sent = True
            pyautogui.moveTo(end_x, end_y, duration=0.2)
        finally:
            if down_sent:
                pyautogui.mouseUp(button="left")
        return _delivery_receipt("physical_drag", native=False)

    if action == "type_text":
        expected = {"action", "text", "interval_s"}
        if set(data) - expected or "text" not in data:
            raise AgentRequestError(400, "invalid_schema", "invalid type_text fields")
        text = data["text"]
        interval = data.get("interval_s", 0.05)
        if not isinstance(text, str) or len(text) > _MAX_TEXT_CHARS:
            raise AgentRequestError(
                400, "invalid_schema", "text exceeds the bounded string contract"
            )
        if (
            isinstance(interval, bool)
            or not isinstance(interval, (int, float))
            or not 0 <= float(interval) <= 1
        ):
            raise AgentRequestError(
                400, "invalid_schema", "interval_s must be between 0 and 1"
            )
        import pyautogui  # noqa: PLC0415 - Windows-only, lazy by design

        pyautogui.FAILSAFE = False
        if text:
            foreground = _foreground_window_identity()
            if foreground is None:
                raise AgentRequestError(
                    503,
                    "input_focus_unavailable",
                    "cannot bind keyboard input to a foreground window",
                )
            target = _INPUT_TARGET["window"]
            if not callable(keyboard_guard) and target not in (None, foreground):
                # Something else (a notification, another app) took the
                # foreground after the click that focused the field. Typing
                # now would send the value to that window (#2809).
                raise AgentRequestError(
                    409,
                    "input_focus_not_target",
                    "the foreground window is not the one the last click "
                    "focused; no key was sent",
                )

            def require_foreground() -> None:
                if callable(keyboard_guard):
                    keyboard_guard()
                if _foreground_window_identity() != foreground:
                    raise AgentRequestError(
                        409,
                        "input_focus_changed",
                        "foreground window changed during typing; delivery may be partial",
                    )

            if text.isascii():
                for index, char in enumerate(text):
                    require_foreground()
                    if callable(keyboard_guard):
                        _guarded_key_chord(pyautogui, [char], require_foreground)
                    else:
                        pyautogui.write(char, interval=0, _pause=False)
                    require_foreground()
                    if index + 1 < len(text):
                        time.sleep(float(interval))
            else:
                if not clipboard_prepared:
                    _prepare_keyboard_input(data)
                require_foreground()
                if callable(keyboard_guard):
                    _guarded_key_chord(pyautogui, ["ctrl", "v"], require_foreground)
                else:
                    pyautogui.hotkey("ctrl", "v")
                require_foreground()
        return _delivery_receipt("physical_type_text", native=False)

    if action == "press":
        if set(data) != {"action", "keys"}:
            raise AgentRequestError(400, "invalid_schema", "invalid press fields")
        keys = data["keys"]
        if (
            not isinstance(keys, list)
            or not 1 <= len(keys) <= 4
            or any(not isinstance(key, str) or not 1 <= len(key) <= 32 for key in keys)
        ):
            raise AgentRequestError(
                400, "invalid_schema", "keys must contain 1-4 bounded strings"
            )
        import pyautogui  # noqa: PLC0415 - Windows-only, lazy by design

        pyautogui.FAILSAFE = False
        switches_window = _switches_window(keys)
        if not callable(keyboard_guard) and not switches_window:
            _require_key_target()
        if callable(keyboard_guard):
            _guarded_key_chord(pyautogui, keys, keyboard_guard)
        elif len(keys) == 1:
            pyautogui.press(keys[0])
        else:
            pyautogui.hotkey(*keys)
        if switches_window:
            # The next app is not known yet.
            _INPUT_TARGET["window"] = None
            _KEY_TARGET["process"] = None
        return _delivery_receipt("physical_press", native=False)

    if set(data) != {"action", "horizontal_notches", "vertical_notches"}:
        raise AgentRequestError(400, "invalid_schema", "invalid scroll fields")
    horizontal = _bounded_int(
        data["horizontal_notches"], "horizontal_notches", limit=1000
    )
    vertical = _bounded_int(data["vertical_notches"], "vertical_notches", limit=1000)
    import pyautogui  # noqa: PLC0415 - Windows-only, lazy by design

    pyautogui.FAILSAFE = False
    if vertical:
        pyautogui.scroll(vertical)
    if horizontal:
        pyautogui.hscroll(horizontal)
    return _delivery_receipt("physical_scroll", native=False)


class _NotChecked:
    """What a provider read that raised hands back: nothing was read."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "NOT_CHECKED"


#: A probe that raised. It is never a value; every caller maps it to its own
#: refusal. (Same rule as native_value.probe; this file runs copied, alone.)
NOT_CHECKED = _NotChecked()
_T = TypeVar("_T")


def _probe(read: Callable[[], _T]) -> _T | _NotChecked:
    """Run one accessibility-provider read; any ``Exception`` is NOT_CHECKED.

    The agent runs from copied stdlib files, so it cannot import
    ``openadapt_flow.verdict.observe``; this is the same rule. A failure
    never becomes a default value here, and no exception text crosses it.
    """
    try:
        return read()
    except Exception:  # noqa: BLE001 - every provider failure is NOT_CHECKED
        return NOT_CHECKED


def _control_value(control: object, attr: str, default: object = "") -> object:
    try:
        return getattr(control, attr, default)
    except Exception:  # noqa: BLE001 - accessibility providers are fallible
        return default


def _parent(
    control: object, *, get: Callable[..., Any] = _control_value
) -> Optional[object]:
    method = get(control, "GetParentControl", None)
    try:
        return method() if callable(method) else None
    except Exception:  # noqa: BLE001
        return None


def _window_name(
    control: object, *, get: Callable[..., Any] = _control_value
) -> Optional[str]:
    node: Optional[object] = control
    for _ in range(_MAX_UIA_DEPTH):
        if str(get(node, "ControlTypeName", "")) == "WindowControl":
            value = " ".join(str(get(node, "Name", "") or "").split())
            return value or None
        node = _parent(node, get=get)
        if node is None:
            break
    return None


def _role(
    control: object, *, get: Callable[..., Any] = _control_value
) -> Optional[str]:
    control_type = str(get(control, "ControlTypeName", ""))
    if control_type == "SplitButtonControl":
        return "button"
    return _CONTROL_TO_ROLE.get(control_type)


def _bounds(
    control: object, *, get: Callable[..., Any] = _control_value
) -> Optional[list[int]]:
    rect: Any = get(control, "BoundingRectangle", None)
    try:
        if rect is None or rect.right <= rect.left or rect.bottom <= rect.top:
            return None
        return [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)]
    except Exception:  # noqa: BLE001
        return None


def _uniquely_names(auto: Any, locator: dict[str, Any], control: object) -> bool:
    """True when ``locator`` matches exactly one element now, and it is ``control``."""
    found, truncated = _find_candidates(locator, auto)
    if truncated or len(found) != 1:
        return False
    mine = _candidate(control)
    return mine is not None and hmac.compare_digest(
        mine["fingerprint"], found[0][1]["fingerprint"]
    )


def _centered_on(control: object, x: int, y: int) -> bool:
    """True when (x, y) lies in the middle half of the control, on both axes."""
    bounds = _bounds(control)
    if bounds is None:
        return False
    left, top, right, bottom = bounds
    return (
        abs(2 * x - (left + right)) <= (right - left) / 2
        and abs(2 * y - (top + bottom)) <= (bottom - top) / 2
    )


def _locator_from_control(
    control: object, *, get: Callable[..., Any] = _control_value
) -> Optional[dict[str, Any]]:
    automation_id = str(get(control, "AutomationId", "") or "") or None
    name = " ".join(str(get(control, "Name", "") or "").split()) or None
    role = _role(control, get=get)
    if not automation_id and not (role and name):
        return None
    return {
        "automation_id": automation_id,
        "role": role,
        "name": name,
        "window_name": _window_name(control, get=get),
    }


_MAX_IDENTITY_TEXT = 512


class _IdentityUnreadable(Exception):
    """One identity read failed; the identity is refused, never truncated."""


def _identity_text(control: object, attr: str) -> Optional[str]:
    try:
        raw = getattr(control, attr, "")
    except Exception as exc:  # noqa: BLE001 - providers are fallible
        raise _IdentityUnreadable(attr) from exc
    value = " ".join(str(raw or "").split())
    if len(value) > _MAX_IDENTITY_TEXT:
        # Two long rows sharing a prefix would read the same if cut short.
        raise _IdentityUnreadable(attr)
    return value or None


def _identity_parent(control: object) -> Optional[object]:
    try:
        return control.GetParentControl()  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001 - a fault is not the root
        raise _IdentityUnreadable("parent") from exc


def _element_identity(control: object) -> Optional[dict[str, Any]]:
    """Describe one element by role, name, AutomationId and its window path.

    The ancestry runs parent-first up to and including the top-level window,
    the outermost ``WindowControl`` below the desktop root. An owned dialog
    sits under its owner, so ``window`` is then the owner's name and the
    dialog appears in ``ancestry``. Returns None, never a partial identity,
    when the element has neither an AutomationId nor a role and name, when a
    provider read fails, when a name is longer than the bound, or when the
    chain does not reach a desktop root within ``_MAX_UIA_DEPTH`` parents.
    ``process`` is None when the executable cannot be read; a consumer must
    never treat two None processes as the same.
    """
    try:
        role = _role(control)
        name = _identity_text(control, "Name")
        automation_id = _identity_text(control, "AutomationId")
        if not automation_id and not (role and name):
            return None
        chain: list[object] = []
        node = _identity_parent(control)
        for _ in range(_MAX_UIA_DEPTH):
            if node is None:
                break
            chain.append(node)
            node = _identity_parent(node)
        else:
            return None
        if (
            not chain
            or str(_control_value(chain[-1], "ControlTypeName", "")) != "PaneControl"
        ):
            return None  # the last node must be the desktop root
        window_index = None
        for index, ancestor in enumerate(chain[:-1]):
            if str(_control_value(ancestor, "ControlTypeName", "")) == "WindowControl":
                window_index = index
        if window_index is None:
            return None
        ancestry = [
            [_role(ancestor), _identity_text(ancestor, "Name")]
            for ancestor in chain[: window_index + 1]
        ]
    except _IdentityUnreadable:
        return None
    process_id = _control_value(control, "ProcessId", 0)
    return {
        "source": "uia",
        "role": role,
        "name": name,
        "automation_id": automation_id,
        "ancestry": ancestry,
        "window": ancestry[-1][1],
        "process": _process_image_identifier(
            process_id if isinstance(process_id, int) else 0
        ),
    }


#: UIA control type -> the authoring observation's role vocabulary (the one
#: the browser tree uses). Only types ``element-identity-at`` resolves to
#: themselves are listed, so a click on a listed control reads back the
#: identity the tree gave it.
_AUTHORING_ROLES = {
    "ButtonControl": "button",
    "SplitButtonControl": "button",
    "HyperlinkControl": "link",
    "MenuItemControl": "menu_item",
    "TabItemControl": "tab",
    "ListItemControl": "list_item",
    "CheckBoxControl": "checkbox",
    "RadioButtonControl": "radio",
    "EditControl": "text_input",
}
_MAX_AUTHORING_NODES = 200
_AUTHORING_DEADLINE_S = 8.0


def _authoring_root(auto: Any) -> Optional[object]:
    """The outermost window below the desktop that holds the foreground window."""
    try:
        node = auto.GetForegroundControl()
    except Exception:  # noqa: BLE001 - no foreground window is an empty tree
        return None
    window: Optional[object] = None
    for _ in range(_MAX_UIA_DEPTH):
        if node is None:
            break
        if str(_control_value(node, "ControlTypeName", "")) == "WindowControl":
            window = node
        node = _parent(node)
    return window


def _top_level_window(user32: Any, control: object) -> Optional[dict[str, int]]:
    """``{hwnd, pid}`` of the top-level window ``control`` is in, or None.

    The same window ``/window/root-at`` names for a point over the control
    (``GetAncestor(GA_ROOT)``): a click by node is refused when the window
    under its point is another one, such as a second window of the same app
    with the same title. None without Win32 or on any failure.
    """
    if user32 is None:
        return None
    try:
        hwnd = _window_handle(control)
        root = (user32.ancestor(hwnd, _GA_ROOT) or hwnd) if hwnd else 0
        pid = user32.pid_of(root) if root else 0
    except Exception:  # noqa: BLE001 - an unreadable window is no window
        return None
    if not root or not pid:
        return None
    return {"hwnd": int(root), "pid": int(pid)}


def _authoring_tree(auto: Any) -> dict[str, Any]:
    """The foreground app's controls, each with its ``element-identity-at`` identity.

    Lists, in tree order, the controls of the roles in ``_AUTHORING_ROLES``
    that have an identity (an AutomationId, or a role and a name), at most
    ``_MAX_AUTHORING_NODES`` on screen and as many off screen. ``identity`` is
    exactly what ``/uia/element-identity-at`` returns for that control, and
    ``window`` its top-level window (:func:`_top_level_window`). An
    off-screen control (scrolled out of view) has ``offscreen: true`` and no
    pixels: it can't be clicked, but it counts when a caller checks that an
    identity is unique. Bounds are screen pixels ``{x, y, w, h}``.
    ``truncated`` is true when a cap, the visit budget or the deadline cut the
    walk short.
    """
    root = _authoring_root(auto)
    if root is None:
        return {"status": "ok", "tree": [], "window": None, "truncated": False}
    user32 = _user32_factory() if os.name == "nt" else None
    started = time.monotonic()
    nodes: list[dict[str, Any]] = []
    shown = hidden = 0
    truncated = False
    visited = 0
    stack: list[tuple[object, int]] = [(root, 0)]
    while stack:
        control, depth = stack.pop()
        visited += 1
        if (
            visited > _MAX_UIA_NODES
            or shown >= _MAX_AUTHORING_NODES
            or hidden >= _MAX_AUTHORING_NODES
            or time.monotonic() - started > _AUTHORING_DEADLINE_S
        ):
            truncated = True
            break
        control_type = str(_control_value(control, "ControlTypeName", ""))
        role = _AUTHORING_ROLES.get(control_type)
        if role is not None:
            identity = _element_identity(control)
            bounds = _bounds(control)
            offscreen = bounds is None or bool(
                _control_value(control, "IsOffscreen", False)
            )
            if identity is not None:
                if offscreen:
                    hidden += 1
                else:
                    shown += 1
                nodes.append(
                    {
                        "role": role,
                        "control_type": control_type,
                        "automation_id": identity["automation_id"],
                        "class_name": str(
                            _control_value(control, "ClassName", "") or ""
                        )[:64]
                        or None,
                        "name": identity["name"],
                        "enabled": bool(_control_value(control, "IsEnabled", True)),
                        "focused": bool(
                            _control_value(control, "HasKeyboardFocus", False)
                        ),
                        "backend_pixels": (
                            None
                            if offscreen or bounds is None
                            else {
                                "x": bounds[0],
                                "y": bounds[1],
                                "w": bounds[2] - bounds[0],
                                "h": bounds[3] - bounds[1],
                            }
                        ),
                        "offscreen": offscreen,
                        "identity": identity,
                        "window": _top_level_window(user32, control),
                    }
                )
        if depth < _MAX_UIA_DEPTH:
            stack.extend((c, depth + 1) for c in reversed(_children(control)))
    window_bounds = _bounds(root)
    process_id = _control_value(root, "ProcessId", 0)
    window: dict[str, Any] = {
        "process_name": _process_image_identifier(
            process_id if isinstance(process_id, int) else 0
        ),
        "bounds": (
            {
                "x": window_bounds[0],
                "y": window_bounds[1],
                "w": window_bounds[2] - window_bounds[0],
                "h": window_bounds[3] - window_bounds[1],
            }
            if window_bounds is not None
            else None
        ),
    }
    return {"status": "ok", "tree": nodes, "window": window, "truncated": truncated}


def _locator_payload(value: object) -> dict[str, Any]:
    data = _exact_object(
        value,
        optional=frozenset({"automation_id", "role", "name", "window_name"}),
        label="locator",
    )
    out: dict[str, Any] = {}
    for key in ("automation_id", "role", "name", "window_name"):
        item = data.get(key)
        if item is not None and (
            not isinstance(item, str) or not 1 <= len(item) <= 512
        ):
            raise AgentRequestError(
                400, "invalid_schema", f"locator.{key} must be a bounded string or null"
            )
        out[key] = item or None
    if not out["automation_id"] and not (out["role"] and out["name"]):
        raise AgentRequestError(
            400, "invalid_locator", "locator needs automation_id or exact role+name"
        )
    if out["role"] and out["role"] not in _ROLE_TO_CONTROL:
        raise AgentRequestError(400, "invalid_locator", "unsupported locator role")
    return out


def _runtime_id(
    control: object, *, get: Callable[..., Any] = _control_value
) -> list[int]:
    """Return UIA's per-element runtime id as a bounded JSON value."""
    method = get(control, "GetRuntimeId", None)
    try:
        value = list(method()) if callable(method) else []
    except Exception:  # noqa: BLE001 - some providers omit RuntimeId
        return []
    if len(value) > 64 or any(
        isinstance(item, bool) or not isinstance(item, int) for item in value
    ):
        return []
    return value


def _target_fingerprint(
    control: object,
    candidate: dict[str, Any],
    *,
    get: Callable[..., Any] = _control_value,
) -> str:
    """Bind resolution to this exact live UIA element and geometry.

    The locator alone is intentionally insufficient: a closed/reopened window
    can expose the same AutomationId/name while referring to a different live
    control. RuntimeId/process/handle and bounds make that replacement (or a
    move that would invalidate the recorded verification point) stale.
    """
    identity = {
        "locator": {
            key: candidate.get(key)
            for key in ("automation_id", "role", "name", "window_name")
        },
        "bounds": candidate.get("bounds"),
        "runtime_id": _runtime_id(control, get=get),
        "process_id": get(control, "ProcessId", 0),
        "native_window_handle": get(control, "NativeWindowHandle", 0),
        "class_name": str(get(control, "ClassName", "") or ""),
    }
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _uia_labeled_by(control: object) -> Optional[object]:
    """The raw UIA LabeledBy element for ``control``, or None."""

    # The typed COM getter returns IUIAutomationElement directly. The generic
    # GetPropertyValue API returns VT_UNKNOWN, not a uiautomation Control.
    element = _control_value(control, "Element", None)
    return _control_value(element, "CurrentLabeledBy", None)


def _uia_field_label(control: object) -> Optional[str]:
    """Best human label for one focused UIA control: LabeledBy then Name."""

    labeled = _uia_labeled_by(control)
    if labeled is not None:
        name = " ".join(str(_control_value(labeled, "CurrentName", "") or "").split())
        if name:
            return name
    name = " ".join(str(_control_value(control, "Name", "") or "").split())
    return name or None


def _focused_target_control(
    auto: Any, *, verify_locator_uniqueness: bool = True
) -> Optional[tuple[object, dict[str, Any]]]:
    """Read actual focus; census at observation/handoff, runtime identity at edges.

    A lease already names one exact native runtime element. Per-edge checks
    re-read focus twice, locator, RuntimeId/process/HWND/class, bounds and hit
    test. They do not resolve a locator again or choose a replacement target.
    """
    try:
        focused = auto.GetFocusedControl()
    except Exception:  # noqa: BLE001 - no observation, no target evidence
        return None
    node = focused
    target = None
    for _ in range(6):
        if node is None:
            return None
        if str(_control_value(node, "ControlTypeName", "")) in _ACTIONABLE_TYPES:
            target = node
            break
        node = _parent(node)
    if target is None:
        return None
    candidate = _candidate(target)
    if candidate is None:
        return None
    if verify_locator_uniqueness:
        locator = {
            key: candidate.get(key)
            for key in ("automation_id", "role", "name", "window_name")
        }
        found, truncated = _find_candidates(locator, auto)
        if (
            truncated
            or len(found) != 1
            or not hmac.compare_digest(
                found[0][1]["fingerprint"], candidate["fingerprint"]
            )
        ):
            return None
    if not _hits_target(auto, target, candidate):
        return None
    # Focus may change while enumerating the tree: the second live read must
    # identify the same runtime control, not merely the same label.
    try:
        current = auto.GetFocusedControl()
    except Exception:  # noqa: BLE001
        return None
    if (
        current is None
        or _runtime_id(current) != _runtime_id(focused)
        or not _runtime_id(focused)
    ):
        return None
    latest = _candidate(target)
    if latest is None or not hmac.compare_digest(
        latest["fingerprint"], candidate["fingerprint"]
    ):
        return None
    return target, candidate


def _focused_target(
    auto: Any, *, verify_locator_uniqueness: bool = True
) -> Optional[dict[str, Any]]:
    observed = _focused_target_control(
        auto, verify_locator_uniqueness=verify_locator_uniqueness
    )
    return observed[1] if observed is not None else None


def _editable_value_observation(auto: Any, payload: dict[str, Any]) -> dict[str, Any]:
    data = _exact_object(
        payload,
        optional=frozenset({"x", "y", "expected_fingerprint"}),
        label="editable-value",
    )
    if ("x" in data) != ("y" in data):
        raise AgentRequestError(
            400, "invalid_schema", "editable value point requires x and y"
        )
    point = (
        (_bounded_int(data["x"], "x"), _bounded_int(data["y"], "y"))
        if "x" in data
        else None
    )
    expected = data.get("expected_fingerprint")
    if expected is not None and (
        not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected)
    ):
        raise AgentRequestError(
            400, "invalid_schema", "editable value binding requires exact fingerprint"
        )

    def unavailable(reason: str) -> dict[str, Any]:
        return {"status": "unavailable", "complete": False, "reason": reason}

    observed = _focused_target_control(auto)
    if observed is None:
        return unavailable("focused_target_unavailable_or_ambiguous")
    control, candidate = observed
    fingerprint = candidate["fingerprint"]
    if expected is not None and not hmac.compare_digest(expected, fingerprint):
        return unavailable("bound_target_changed")
    left, top, right, bottom = candidate["bounds"]
    if point is not None and not (
        left <= point[0] < right and top <= point[1] < bottom
    ):
        return unavailable("point_outside_focused_target")

    def current_binding() -> Optional[str]:
        current = _focused_target_control(auto, verify_locator_uniqueness=False)
        return current[1]["fingerprint"] if current is not None else None

    result = _native_value_api().observe_complete_value(
        control, identity=current_binding, require_editable=True
    )
    if not result.complete or result.proof is None or result.value is None:
        return unavailable(result.reason or "value_observation_unavailable")
    if current_binding() != fingerprint:
        return unavailable("observation_changed")
    return {
        "status": "ok",
        "schema": "openadapt.native-editable-value/v2",
        "complete": True,
        "value": result.value,
        "completeness_proof": result.proof.payload(),
        "target_fingerprint": fingerprint,
        "bounds": candidate["bounds"],
        "point": candidate["point"],
    }


def _focused_field_label(auto: Any) -> Optional[str]:
    """Label of the one focused UIA control, or None."""

    try:
        focused = auto.GetFocusedControl()
    except Exception:  # noqa: BLE001
        return None
    if focused is None:
        return None
    return _uia_field_label(focused)


def _candidate(
    control: object, *, get: Callable[..., Any] = _control_value
) -> Optional[dict[str, Any]]:
    locator = _locator_from_control(control, get=get)
    bounds = _bounds(control, get=get)
    if locator is None or bounds is None:
        return None
    role = locator["role"]
    operations = {
        "button": ["invoke"],
        "link": ["invoke"],
        "menuitem": ["invoke"],
        "textbox": ["focus"],
        "checkbox": ["toggle"],
        "radio": ["select"],
        "tab": ["select"],
        "listitem": ["select"],
    }.get(role, [])
    candidate = {
        **locator,
        "bounds": bounds,
        "point": [int((bounds[0] + bounds[2]) / 2), int((bounds[1] + bounds[3]) / 2)],
        "supported_operations": operations,
    }
    candidate["fingerprint"] = _target_fingerprint(control, candidate, get=get)
    return candidate


def _affirmatively_protected(native_api: Any, error: Exception) -> bool:
    """True only for a positive password verdict, never an unknown status."""
    # Identity with the helper's own enum members; an older helper without
    # them never qualifies, so its stops are unchanged.
    stage = getattr(error, "census_stage", None)
    stages = getattr(native_api, "SensitivityStage", None)
    protected = getattr(getattr(native_api, "EditEvidence", None), "PROTECTED", None)
    if stage is None or stages is None:
        return False
    if stage is getattr(stages, "PROVIDER_REFUSAL", None):
        return True
    return (
        protected is not None
        and stage is getattr(stages, "NATIVE_EDIT", None)
        and getattr(error, "edit_evidence", None) is protected
    )


def _protected_node_excluded(locator: dict[str, Any], control: object) -> bool:
    """Whether a password control provably cannot match ``locator``.

    Only AutomationId and control type are read: neither is field content. A
    locator that could still name the control (role+name only, or a matching
    id and role) cannot rule it out, and neither can an unreadable selector or
    a subtree, so those keep the census incomplete.
    """
    automation_id = _control_value(control, "AutomationId", None)
    type_name = _control_value(control, "ControlTypeName", None)
    if not isinstance(automation_id, str) or not isinstance(type_name, str):
        return False
    role = (
        "button"
        if type_name == "SplitButtonControl"
        else _CONTROL_TO_ROLE.get(type_name)
    )
    expected_id, expected_role = locator.get("automation_id"), locator.get("role")
    if not (
        (expected_id is not None and (automation_id or None) != expected_id)
        or (expected_role is not None and role != expected_role)
    ):
        return False
    children = _control_value(control, "GetChildren", None)
    try:
        return callable(children) and not list(children())
    except Exception:  # noqa: BLE001 - an unknown subtree may hide a match
        return False


def _find_candidates(
    locator: dict[str, Any], auto: Any, *, strict_walk: bool = False
) -> tuple[list[tuple[Any, dict[str, Any]]], bool]:
    try:
        root = auto.GetRootControl()
    except Exception as exc:  # noqa: BLE001
        raise AgentRequestError(
            503, "uia_unavailable", "UI Automation is unavailable"
        ) from exc
    stack: list[tuple[Any, int]] = [(root, 0)]
    found: list[tuple[Any, dict[str, Any]]] = []
    visited = 0
    native_api = None

    def incomplete(stage: str, error: Exception | None = None):
        # Fixture diagnostics stay in the guest log. Never log control metadata
        # or provider exceptions, including their messages.
        if strict_walk and os.environ.get("OAFLOW_AGENT_TRACE_CENSUS") == "1":
            if native_api is not None and isinstance(
                error, native_api.ValueUnavailable
            ):
                stage = "sensitivity"
                # Older standalone helpers report the coarse stage. Only the
                # matching helper's enum may supply a more precise log label.
                detail = getattr(error, "census_stage", None)
                if type(detail) is getattr(native_api, "SensitivityStage", None):
                    stage = detail.value
                    if detail is native_api.SensitivityStage.NATIVE_EDIT:
                        label = getattr(
                            native_api.ValueUnavailable,
                            "native_edit_census_label",
                            None,
                        )
                        if label is not None:
                            stage = label(error)
            try:
                print(
                    f"[win-agent] strict census stop: {stage}",
                    file=sys.stderr,
                    flush=True,
                )
            except (OSError, ValueError):
                pass
        return found, True

    while stack:
        control, depth = stack.pop()
        visited += 1
        if visited > _MAX_UIA_NODES:
            return incomplete("node_limit")
        possible = False
        if strict_walk:
            # A failed selector/bounds read cannot hide a second match and
            # turn a partial query into unique value authority.
            try:
                native_api = _native_value_api()
                try:
                    native_api.require_non_sensitive_structure(control)
                except native_api.ValueUnavailable as exc:
                    if not (
                        _affirmatively_protected(native_api, exc)
                        and _protected_node_excluded(locator, control)
                    ):
                        raise
                    # A password field the locator provably cannot name is
                    # no candidate. Its Name and value are never read.
                    continue
                facts = {
                    key: _read_control_value(control, key, None)
                    for key in ("AutomationId", "Name", "ControlTypeName")
                }
                _native_value_api().require_non_sensitive_structure(control)
                if any(not isinstance(value, str) for value in facts.values()):
                    return incomplete("selector_property")
                possible = all(
                    expected is None or actual == expected
                    for expected, actual in (
                        (locator.get("automation_id"), facts["AutomationId"] or None),
                        (locator.get("name"), " ".join(facts["Name"].split()) or None),
                        (
                            locator.get("role"),
                            "button"
                            if facts["ControlTypeName"] == "SplitButtonControl"
                            else _CONTROL_TO_ROLE.get(facts["ControlTypeName"]),
                        ),
                    )
                )
                if possible:
                    node = control
                    for _ in range(_MAX_UIA_DEPTH + 1):
                        if node is None:
                            break
                        if (
                            _read_control_value(node, "ControlTypeName", None)
                            == "WindowControl"
                        ):
                            if not isinstance(
                                _read_control_value(node, "Name", None), str
                            ):
                                return incomplete("ancestor_name")
                            break
                        node = _parent(node, get=_read_control_value)
                    else:
                        return incomplete("ancestor_depth")
            except Exception as exc:  # noqa: BLE001 - unknown query scope is incomplete
                return incomplete("selector", exc)
        if strict_walk and not possible:
            # The guarded facts above already rule this control out: its
            # AutomationId, Name and role are the same values _candidate would
            # compare, so it can't match. Skipping the second, guarded read of
            # its metadata, bounds and window ancestry changes no match set,
            # and keeps a census of a large window inside the client's
            # timeout. (A control whose guard starts refusing after its facts
            # were read no longer marks the census incomplete; its facts
            # already ruled it out.)
            candidate = None
        else:
            try:
                candidate = _candidate(
                    control,
                    get=_read_control_value if strict_walk else _control_value,
                )
            except Exception as exc:  # noqa: BLE001 - changing sensitive metadata is no complete census
                if strict_walk:
                    return incomplete("candidate_properties", exc)
                raise
        if strict_walk and possible and candidate is None:
            return incomplete("candidate_unavailable")
        if candidate is not None:
            matches = True
            for key in ("automation_id", "role", "name", "window_name"):
                expected = locator.get(key)
                if expected is not None and candidate.get(key) != expected:
                    matches = False
                    break
            if matches:
                found.append((control, candidate))
                if len(found) >= _MAX_UIA_CANDIDATES:
                    return incomplete("candidate_limit")
        if depth >= _MAX_UIA_DEPTH and not strict_walk:
            continue
        children = _control_value(control, "GetChildren", None)
        try:
            if strict_walk and not callable(children):
                return incomplete("children_unavailable")
            values = list(children()) if callable(children) else []
        except Exception:  # noqa: BLE001
            if strict_walk:
                return incomplete("children_error")
            values = []
        if depth >= _MAX_UIA_DEPTH:
            if values:
                return incomplete("depth_limit")
            continue
        stack.extend((child, depth + 1) for child in reversed(values))
    return found, False


def _structured_text_at(auto: Any, x: int, y: int) -> Optional[str]:
    try:
        element = auto.ControlFromPoint(x, y)
    except Exception:  # noqa: BLE001
        return None
    if element is None:
        return None
    row = element
    found_row = False
    for _ in range(6):
        if str(_control_value(row, "ControlTypeName", "")) in {
            "DataItemControl",
            "ListItemControl",
            "TreeItemControl",
            "TableRowControl",
        }:
            found_row = True
            break
        row = _parent(row)
        if row is None:
            break
    if not found_row or row is None:
        return None
    own = element
    for _ in range(6):
        parent = _parent(own)
        if parent is None:
            own = None
            break
        if parent is row:
            break
        own = parent
    parts: list[str] = []
    children = _control_value(row, "GetChildren", None)
    try:
        for child in children() if callable(children) else []:
            if own is not None and child is own:
                continue
            name = str(_control_value(child, "Name", "") or "")
            if name:
                parts.append(name)
    except Exception:  # noqa: BLE001
        pass
    if not parts:
        name = str(_control_value(row, "Name", "") or "")
        if name:
            parts.append(name)
    value = " ".join(" ".join(parts).split())
    return value or None


_CENSUS_ROW_TYPES = frozenset(
    {"DataItemControl", "ListItemControl", "TreeItemControl", "TableRowControl"}
)
_MAX_CENSUS_ROWS = 2000
_SINGLE_NUMBER = re.compile(r"^\D*(\d+)\D*$")
# Mirror of identity_census.positional_id.
_POSITION_WORDS = (
    "row|item|idx|index|cell|col|column|line|pos|position|listviewitem|node|child"
)
_POSITION_TOKEN = re.compile(rf"^(?:(?:{_POSITION_WORDS})\d+|r\d+c\d+)$", re.IGNORECASE)
_POSITION_WORD_TOKEN = re.compile(rf"^(?:{_POSITION_WORDS}|r|c)$", re.IGNORECASE)


def _positional_id(value: str, index: int) -> bool:
    """Whether a row id names a position (``row-3``, ``r3c2``) not a record."""

    tokens = [t for t in re.split(r"[^A-Za-z0-9]+", value) if t]
    if any(_POSITION_TOKEN.match(t) for t in tokens):
        return True
    for word, following in zip(tokens, tokens[1:]):
        if _POSITION_WORD_TOKEN.match(word) and following.isdigit():
            return True
    if len(tokens) > 1 and all(t.isdigit() and len(t) <= 3 for t in tokens):
        return True
    match = _SINGLE_NUMBER.match(value)
    return bool(match and int(match.group(1)) in (index, index + 1))


def _row_identity(row: object, excluded: Optional[int]) -> Optional[str]:
    """A row's identity as ``_structured_text_at`` reads it, by child index."""

    parts: list[str] = []
    for index, child in enumerate(_children(row)):
        if excluded is not None and index == excluded:
            continue
        name = str(_control_value(child, "Name", "") or "")
        if name:
            parts.append(name)
    if not parts:
        name = str(_control_value(row, "Name", "") or "")
        if name:
            parts.append(name)
    value = " ".join(" ".join(parts).split())
    return value or None


def _census_record_key(
    row: object, branch: Optional[object], index: int
) -> Optional[str]:
    """The row's AutomationIds (row and target branch), minus positional ones."""

    keys: set[str] = set()
    for control in (row, branch):
        if control is None:
            continue
        value = str(_control_value(control, "AutomationId", "") or "").strip()
        if not value or len(value) > 256:
            continue
        if _positional_id(value, index):
            continue
        keys.add(f"automation-id={value}")
    return "\n".join(sorted(keys)) or None


def _identity_candidates_at(auto: Any, x: int, y: int) -> Optional[dict[str, Any]]:
    """Census of the shown rows that read the same as the row at (x, y).

    Mirrors ``_structured_text_at`` (and ``identity_census.tree_row_census``
    in the openadapt_flow package, which this guest copy cannot import): the
    record row is the nearest data, list, tree or table-row item; its identity
    is its children's names except the clicked cell; every sibling row of the
    same control type is read at the same child index. A container whose Grid
    pattern reports more rows than it exposes, or a scrollable container that
    realizes items on demand (ItemContainer pattern), is ``incomplete``: its
    off-screen rows are not in the tree. ``{"row": False}`` when the point is
    in no row; None when UIA fails.
    """
    try:
        element = auto.ControlFromPoint(x, y)
    except Exception:  # noqa: BLE001
        return None
    if element is None:
        return None
    row: Optional[object] = element
    for _ in range(6):
        if str(_control_value(row, "ControlTypeName", "")) in _CENSUS_ROW_TYPES:
            break
        row = _parent(row)
        if row is None:
            break
    else:
        row = None
    if row is None or (
        str(_control_value(row, "ControlTypeName", "")) not in _CENSUS_ROW_TYPES
    ):
        return {"row": False}
    own: Optional[object] = element
    for _ in range(6):
        parent = _parent(own)
        if parent is None:
            own = None
            break
        if parent is row:
            break
        own = parent
    row_children = _children(row)
    excluded = next(
        (i for i, child in enumerate(row_children) if own is not None and child is own),
        None,
    )
    branch = row_children[excluded] if excluded is not None else None
    target_identity = _row_identity(row, excluded)
    if not target_identity:
        return None
    container = _parent(row)
    row_type = str(_control_value(row, "ControlTypeName", ""))
    siblings = _children(container) if container is not None else [row]
    rows = [
        c
        for c in siblings
        if c is row or str(_control_value(c, "ControlTypeName", "")) == row_type
    ]

    # The target row's own wrapper may differ from the sibling's; locate it by
    # runtime id when the provider exposes one, else by bounds.
    def same(a: object, b: object) -> bool:
        if a is b:
            return True
        compare = getattr(auto, "ControlsAreSame", None)
        if callable(compare):
            try:
                return bool(compare(a, b))
            except Exception:  # noqa: BLE001
                pass
        return _bounds(a) is not None and _bounds(a) == _bounds(b)

    row_index = next((i for i, c in enumerate(rows) if same(c, row)), None)
    incomplete = len(rows) > _MAX_CENSUS_ROWS or row_index is None
    if container is not None and not incomplete:
        # A provider that fails while answering is not a complete answer.
        try:
            grid_get = _control_value(container, "GetGridPattern", None)
            grid = grid_get() if callable(grid_get) else None
            declared = int(grid.RowCount) if grid is not None else None
            scroll_get = _control_value(container, "GetScrollPattern", None)
            scroll = scroll_get() if callable(scroll_get) else None
            scrollable = (
                bool(scroll.VerticallyScrollable) if scroll is not None else False
            )
            items_get = _control_value(container, "GetItemContainerPattern", None)
            realizes = callable(items_get) and items_get() is not None
        except Exception:  # noqa: BLE001
            declared, scrollable, realizes, incomplete = None, True, True, True
        if declared is not None and declared > len(rows):
            incomplete = True
        if scrollable and realizes:
            incomplete = True
    result: dict[str, Any] = {
        "record_key": _census_record_key(row, branch, row_index or 0),
        "incomplete": incomplete,
        "top_level": True,
        "candidates": [],
    }
    if incomplete:
        return result
    origin = _bounds(row)
    for index, candidate in enumerate(rows):
        is_self = index == row_index
        if is_self:
            observed: Optional[str] = target_identity
            candidate_branch = branch
        else:
            observed = _row_identity(candidate, excluded)
            kids = _children(candidate)
            if row_children and not kids:
                # A row whose cells are not built yet: it cannot be read.
                result["incomplete"] = True
                result["candidates"] = []
                return result
            candidate_branch = (
                kids[excluded]
                if excluded is not None and excluded < len(kids)
                else None
            )
        if observed != target_identity:
            continue
        here = _bounds(candidate)
        result["candidates"].append(
            {
                "self": is_self,
                "record_key": (
                    result["record_key"]
                    if is_self
                    else _census_record_key(candidate, candidate_branch, index)
                ),
                "dx": here[0] - origin[0] if here and origin else None,
                "dy": here[1] - origin[1] if here and origin else None,
            }
        )
    return result


_ROW_TYPES = frozenset(
    {
        "DataItemControl",
        "ListItemControl",
        "TreeItemControl",
        "TableRowControl",
        "CustomControl",
    }
)
_MAX_READ_TEXT = 4_096
_MAX_READ_ROWS = 200
_MAX_ROW_DEPTH = 4


_STANDALONE_NATIVE_VALUE_API: Any = None


def _native_value_api() -> Any:
    """Use the package helper or load only the exact local deployment sibling.

    The three programmatic launchers use win_agent_native_value.py; the
    documented copied-folder/run_agent.bat route keeps native_value.py. Never
    search installed modules, and refuse conflicting local copies. A process
    binds the selected source once, as it does its own loaded server source.
    """
    if __package__:
        from openadapt_flow.backends.win_agent import native_value

        return native_value
    global _STANDALONE_NATIVE_VALUE_API
    if _STANDALONE_NATIVE_VALUE_API is not None:
        return _STANDALONE_NATIVE_VALUE_API
    import importlib.util
    from pathlib import Path

    directory = Path(__file__).resolve().parent
    sources = []
    for name in ("win_agent_native_value.py", "native_value.py"):
        path = directory / name
        if path.is_symlink():
            raise ImportError("native-value helper must be an exact local file")
        if path.is_file():
            sources.append((path, path.read_bytes()))
    if not sources:
        raise ModuleNotFoundError("exact local native-value helper is missing")
    if any(raw != sources[0][1] for _, raw in sources[1:]):
        raise ImportError("conflicting local native-value helpers")
    path, raw = sources[0]
    key = (
        "_win_agent_native_value_"
        + hashlib.sha256(str(path).encode() + raw).hexdigest()
    )
    spec = importlib.util.spec_from_file_location(key, path)
    if spec is None or spec.loader is None:
        raise ImportError("exact local native-value helper cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    # Execute the exact selected bytes without changing the interpreter's
    # global import cache. The helper uses concrete annotations, so its
    # dataclasses do not need a registered module to resolve forward strings.
    # Do not inherit this server's future-annotations compiler flag.
    exec(compile(raw, str(path), "exec", dont_inherit=True), module.__dict__)
    _STANDALONE_NATIVE_VALUE_API = module
    return module


def _read_control_value(control: object, name: str, default: Any) -> Any:
    """Metadata for a semantic value read, without a sensitivity-order gap."""
    guard = _native_value_api().require_non_sensitive_structure
    guard(control)
    value = _control_value(control, name, default)
    guard(control)
    return value


# This contract belongs to the SERVER consumer semantics, not to the helper.
# Deliberately do not export the historical VALUE_READ_CONTRACT name: old
# backend modules imported it and could falsely advertise a newer parser when
# only this local server module was replaced. Mixed old modules must fail import.
# Updating a helper beside an older server cannot advertise a new read policy.
SERVER_VALUE_READ_CONTRACT = "openadapt.native-value-read/v3"
_EXPECTED_VALUE_PROOF_SCHEMA = "openadapt.native-value-completeness/v3"


def _require_value_contract(value: object) -> None:
    if (
        not isinstance(value, str)
        or value != SERVER_VALUE_READ_CONTRACT
        or _native_value_api().PROOF_SCHEMA != _EXPECTED_VALUE_PROOF_SCHEMA
    ):
        raise AgentRequestError(
            400, "invalid_schema", "incompatible native value contract"
        )


def _value_text(control: object) -> Optional[str]:
    """Bounded non-authorizing preview, only for known non-sensitive controls.

    A protocol declaration never authorizes a getter. Recheck the shared
    sensitive-status guard before/after every capability, value or fallback
    call; changes during a provider call discard the preview and stop fallback.
    """
    guard = _native_value_api().require_non_sensitive_value
    try:
        guard(control)
        for capability in ("GetValuePattern", "GetLegacyIAccessiblePattern"):
            guard(control)
            method = _control_value(control, capability, None)
            guard(control)
            if not callable(method):
                continue
            try:
                pattern = method()
                guard(control)
                value = getattr(pattern, "Value", None)
            except Exception:  # noqa: BLE001 - unsupported capability is no value
                value = None
            guard(control)
            if isinstance(value, str) and (value or capability == "GetValuePattern"):
                return value[:_MAX_READ_TEXT]
        guard(control)
        name = _control_value(control, "Name", "")
        guard(control)
        return name[:_MAX_READ_TEXT] if isinstance(name, str) and name else None
    except Exception:  # noqa: BLE001 - sensitivity and provider failures refuse
        return None


def _children(control: object) -> list[object]:
    method = _control_value(control, "GetChildren", None)
    try:
        return list(method()) if callable(method) else []
    except Exception:  # noqa: BLE001
        return []


def _row_text(row: object) -> Optional[str]:
    parts = [text for text in (_value_text(c) for c in _children(row)) if text]
    if not parts:
        own = _value_text(row)
        return " ".join(own.split()) if own else None
    return " ".join(" ".join(parts).split())[:_MAX_READ_TEXT] or None


def _read_rows(container: object) -> tuple[list[dict[str, Any]], bool]:
    """Row-type descendants of ``container`` (grid or list rows), in order."""
    rows: list[dict[str, Any]] = []
    stack: list[tuple[object, int]] = [
        (child, 1) for child in reversed(_children(container))
    ]
    truncated = False
    while stack:
        control, depth = stack.pop()
        if str(_control_value(control, "ControlTypeName", "")) in _ROW_TYPES:
            bounds = _bounds(control)
            text = _row_text(control)
            if bounds is not None and text:
                cells = []
                for cell in _children(control)[:_MAX_READ_ROWS]:
                    cell_bounds = _bounds(cell)
                    cell_text = _value_text(cell)
                    if cell_bounds is not None and cell_text:
                        cells.append(
                            {
                                "text": " ".join(cell_text.split()),
                                "point": [
                                    int((cell_bounds[0] + cell_bounds[2]) / 2),
                                    int((cell_bounds[1] + cell_bounds[3]) / 2),
                                ],
                            }
                        )
                rows.append(
                    {
                        "text": text,
                        "point": [
                            int((bounds[0] + bounds[2]) / 2),
                            int((bounds[1] + bounds[3]) / 2),
                        ],
                        "cells": cells,
                    }
                )
                if len(rows) >= _MAX_READ_ROWS:
                    truncated = True
                    break
            continue
        if depth < _MAX_ROW_DEPTH:
            stack.extend((c, depth + 1) for c in reversed(_children(control)))
    return rows, truncated


def _window_tree(
    auto: Any, window_name: str, max_nodes: int
) -> tuple[list[dict[str, Any]], bool]:
    """The elements of the top-level windows named ``window_name``.

    Read-only, for an observation: role, name, automation id, bounds and
    depth of each element with a known role or a name, depth first. Values are
    not read: a text box's content shows on screen, and reading it here would
    add a channel the pixels-only surface does not have.
    """
    try:
        root = auto.GetRootControl()
    except Exception as exc:  # noqa: BLE001
        raise AgentRequestError(
            503, "uia_unavailable", "UI Automation is unavailable"
        ) from exc
    nodes: list[dict[str, Any]] = []
    visited = 0
    truncated = False
    for window in _children(root):
        if (
            " ".join(str(_control_value(window, "Name", "") or "").split())
            != window_name
        ):
            continue
        stack: list[tuple[Any, int]] = [(window, 0)]
        while stack:
            control, depth = stack.pop()
            visited += 1
            if visited > _MAX_UIA_NODES or len(nodes) >= max_nodes:
                truncated = True
                break
            bounds = _bounds(control)
            role = _role(control)
            name = " ".join(str(_control_value(control, "Name", "") or "").split())
            if bounds is not None and (role or name):
                nodes.append(
                    {
                        "role": role
                        or str(_control_value(control, "ControlTypeName", "")),
                        "name": name[:_MAX_IDENTITY_TEXT] or None,
                        "automation_id": str(
                            _control_value(control, "AutomationId", "") or ""
                        )
                        or None,
                        "bounds": bounds,
                        "depth": depth,
                    }
                )
            if depth < _MAX_UIA_DEPTH:
                stack.extend((c, depth + 1) for c in reversed(_children(control)))
        if truncated:
            break
    return nodes, truncated


def _perform_uia_initialized(
    auto: Any, operation: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """Perform one typed UIA operation in an initialized COM apartment."""
    if operation == "editable-value":
        return _editable_value_observation(auto, payload)
    if operation == "authoring-tree":
        _exact_object(payload, label=operation)
        return _authoring_tree(auto)
    if operation in {
        "locator-at",
        "element-identity-at",
        "text-at-point",
        "focused-at-point",
        "identity-candidates-at",
    }:
        data = _exact_object(payload, required=frozenset({"x", "y"}), label=operation)
        x = _bounded_int(data["x"], "x")
        y = _bounded_int(data["y"], "y")
        if operation == "text-at-point":
            return {"status": "ok", "text": _structured_text_at(auto, x, y)}
        if operation == "identity-candidates-at":
            return {"status": "ok", "census": _identity_candidates_at(auto, x, y)}
        try:
            element = auto.ControlFromPoint(x, y)
        except Exception as exc:  # noqa: BLE001
            raise AgentRequestError(
                503, "uia_unavailable", "UI Automation is unavailable"
            ) from exc
        if element is None:
            if operation == "element-identity-at":
                return {"status": "ok", "identity": None}
            return {"status": "ok", "locator": None}
        actionable: Optional[object] = None
        node: Optional[object] = element
        for _ in range(6):
            if str(_control_value(node, "ControlTypeName", "")) in _ACTIONABLE_TYPES:
                actionable = node
                break
            node = _parent(node)
            if node is None:
                break
        if operation == "focused-at-point":
            point_control = actionable or element
            try:
                focused = auto.GetFocusedControl()
            except Exception as exc:  # noqa: BLE001
                raise AgentRequestError(
                    503, "uia_unavailable", "focused UIA control is unavailable"
                ) from exc
            if focused is None:
                return {"status": "ok", "focused": False}
            focused_actionable: Optional[object] = None
            node = focused
            for _ in range(6):
                if (
                    str(_control_value(node, "ControlTypeName", ""))
                    in _ACTIONABLE_TYPES
                ):
                    focused_actionable = node
                    break
                node = _parent(node)
                if node is None:
                    break
            focused_control = focused_actionable or focused
            point_candidate = _candidate(point_control)
            focused_candidate = _candidate(focused_control)
            if point_candidate is None or focused_candidate is None:
                return {"status": "ok", "focused": False}
            matches = hmac.compare_digest(
                point_candidate["fingerprint"],
                focused_candidate["fingerprint"],
            )
            return {
                "status": "ok",
                "focused": matches,
                "target_fingerprint": (
                    point_candidate["fingerprint"] if matches else None
                ),
            }
        if operation == "element-identity-at":
            return {
                "status": "ok",
                "identity": _element_identity(actionable or element),
            }
        if actionable is None and not _centered_on(element, x, y):
            # A structural replay acts at the element's centre. A painted
            # toolbar or grid is one large pane whose centre is some other
            # button, so it is no locator for this click.
            return {"status": "ok", "locator": None}
        target = actionable or element
        locator = _locator_from_control(target)
        if locator is not None and not _uniquely_names(auto, locator, target):
            # WPF gives every text box's inner edit AutomationId "textBox":
            # a locator that matches others too could only ever be refused.
            locator = None
        return {"status": "ok", "locator": locator}

    if operation in {"focused-target", "focused-runtime-target"}:
        _exact_object(payload, label=operation)
        return {
            "status": "ok",
            "target": _focused_target(
                auto, verify_locator_uniqueness=operation == "focused-target"
            ),
        }

    if operation == "focused-field-label":
        _exact_object(payload, required=frozenset(), label=operation)
        return {"status": "ok", "label": _focused_field_label(auto)}

    if operation == "tree":
        data = _exact_object(
            payload,
            required=frozenset({"window_name"}),
            optional=frozenset({"max_nodes"}),
            label="uia tree",
        )
        window_name = data["window_name"]
        if not isinstance(window_name, str) or not 1 <= len(window_name) <= 512:
            raise AgentRequestError(
                400, "invalid_schema", "window_name must be a bounded string"
            )
        max_nodes = data.get("max_nodes", _MAX_TREE_NODES)
        if (
            not isinstance(max_nodes, int)
            or isinstance(max_nodes, bool)
            or not 1 <= max_nodes <= _MAX_TREE_NODES
        ):
            raise AgentRequestError(
                400, "invalid_schema", f"max_nodes must be 1..{_MAX_TREE_NODES}"
            )
        nodes, truncated = _window_tree(auto, window_name, max_nodes)
        return {"status": "ok", "nodes": nodes, "truncated": truncated}

    if operation == "read":
        data = _exact_object(
            payload,
            required=frozenset({"locator", "value_contract"}),
            optional=frozenset({"rows"}),
            label="uia read",
        )
        _require_value_contract(data["value_contract"])
        if not isinstance(data.get("rows", False), bool):
            raise AgentRequestError(400, "invalid_schema", "rows must be a boolean")
        read_locator = _locator_payload(data["locator"])
        read_deadline = time.monotonic() + 15.0
        found, truncated = _find_candidates(read_locator, auto, strict_walk=True)
        unique = len(found) == 1 and not truncated
        result: dict[str, Any] = {
            "status": "ok",
            "match": "unique"
            if unique
            else "ambiguous"
            if found or truncated
            else "not_found",
            "candidate_count": len(found),
            "text": None,
            "point": None,
            "complete": False,
            "value_proof": None,
            "value_identity": None,
            "read_scope": read_locator,
            "preview_text": None,
            # A census cut short is not evidence of a second match: keep the
            # refusal, but name it so one candidate never reads as a duplicate.
            "reason": "census_incomplete" if truncated else "not_unique",
        }
        if unique:
            control, candidate = found[0]
            result["point"] = candidate["point"]
            # Existing display previews remain explicit non-authorizing data.
            # A legacy client sees text=None for every unavailable value.
            result["preview_text"] = _value_text(control)

            hwnd = _control_value(control, "NativeWindowHandle", 0)

            def identity() -> Optional[str]:
                # A strict complete census is required at both observation
                # endpoints. Between them, guard the fixed element through a
                # fresh handle lookup, RuntimeId/PID/geometry/locator binding.
                # This is neither continuous global uniqueness nor permission
                # for a future write. Rewalking the whole desktop for every
                # native guard exhausted the unchanged five-second bound.
                try:
                    if (
                        time.monotonic() >= read_deadline
                        or type(hwnd) is not int
                        or hwnd <= 0
                    ):
                        return None
                    live = auto.ControlFromHandle(hwnd)
                    _native_value_api().require_non_sensitive_value(live)
                    current = _candidate(live, get=_read_control_value)
                    _native_value_api().require_non_sensitive_value(live)
                    if (
                        current is None
                        or current["fingerprint"] != candidate["fingerprint"]
                    ):
                        return None
                    return hashlib.sha256(
                        json.dumps(
                            [read_locator, current["fingerprint"]],
                            sort_keys=True,
                            separators=(",", ":"),
                            ensure_ascii=False,
                        ).encode("utf-8")
                    ).hexdigest()
                except Exception:  # noqa: BLE001 - unknown fixed identity refuses
                    return None

            binding = identity()
            observed = _form_field_value(control, identity)
            result["reason"] = observed.reason or "value_identity_changed"
            if observed.complete and observed.proof is not None and binding is not None:
                fresh, cut = _find_candidates(read_locator, auto, strict_walk=True)
                if (
                    not cut
                    and len(fresh) == 1
                    and fresh[0][1]["fingerprint"] == candidate["fingerprint"]
                    and identity() == binding
                ):
                    result.update(
                        text=observed.value,
                        complete=True,
                        reason=None,
                        value_proof=observed.proof.payload(),
                        value_identity=binding,
                    )
        if data.get("rows"):
            # Row/cell concatenation and a bounded preview walk do not prove
            # full text or inventory. No composite row source is qualified.
            preview_rows, _ = _read_rows(found[0][0]) if unique else ([], True)
            result.update(
                rows=None,
                rows_truncated=True,
                rows_complete=False,
                preview_rows=preview_rows,
            )
        return result

    data = _exact_object(
        payload,
        required=frozenset({"locator"}),
        optional=frozenset({"operation", "expected_fingerprint"}),
        label=f"uia {operation}",
    )
    locator = _locator_payload(data["locator"])
    found, truncated = _find_candidates(locator, auto)
    candidates = [candidate for _, candidate in found]
    if operation == "find":
        match = (
            "ambiguous"
            if len(found) > 1 or truncated
            else "unique"
            if len(found) == 1
            else "not_found"
        )
        return {
            "status": "ok",
            "match": match,
            "candidate_count": len(found),
            "truncated": truncated,
            "candidates": candidates,
        }
    if operation != "act":
        raise AgentRequestError(404, "not_found", "unknown UIA operation")
    if len(found) != 1 or truncated:
        code = "ambiguous_target" if found or truncated else "target_not_found"
        raise AgentRequestError(409, code, "UIA target is not uniquely resolvable")
    requested = data.get("operation")
    expected_fingerprint = data.get("expected_fingerprint")
    if requested not in {"click", "double_click"}:
        raise AgentRequestError(400, "unsupported_action", "unsupported UIA action")
    if not isinstance(expected_fingerprint, str) or len(expected_fingerprint) != 64:
        raise AgentRequestError(
            400, "invalid_schema", "expected_fingerprint is required"
        )
    control, candidate = found[0]
    if not hmac.compare_digest(expected_fingerprint, candidate["fingerprint"]):
        raise AgentRequestError(
            409, "stale_target", "UIA target changed after resolution"
        )
    if requested == "double_click":
        raise AgentRequestError(
            409, "native_action_unavailable", "native double-click is unavailable"
        )
    if not _hits_target(auto, control, candidate):
        raise AgentRequestError(
            409,
            "target_obscured",
            "another window or dialog is over the UIA target",
        )
    role = candidate.get("role")
    user32 = _user32_factory() if os.name == "nt" else None
    if user32 is not None:
        hwnd = _window_handle(control)
        _window_guard(user32, hwnd, tuple(candidate["point"]))
        # Read before acting: the action may close the window.
        target_process = (
            user32.pid_of(user32.ancestor(hwnd, _GA_ROOT) or hwnd) or _UNKNOWN_PROCESS
        )
    try:
        if role in {"button", "link", "menuitem"}:
            hwnd = _control_value(control, "NativeWindowHandle", 0)
            if (
                role == "button"
                and user32 is not None
                and isinstance(hwnd, int)
                and hwnd
                and _is_push_button(user32, hwnd)
            ):
                _post_button_click(user32, hwnd)
                delivered = "win32_bm_click"
            else:
                _invoke_off_thread(locator, candidate["fingerprint"])
                delivered = "uia_invoke"
        elif role == "textbox":
            if control.SetFocus() is False:
                raise AgentRequestError(
                    409, "native_action_failed", "native UIA focus was rejected"
                )
            delivered = "uia_focus"
        elif role == "checkbox":
            control.GetTogglePattern().Toggle()
            delivered = "uia_toggle"
        elif role in {"radio", "tab", "listitem"}:
            control.GetSelectionItemPattern().Select()
            delivered = "uia_select"
        else:
            raise AgentRequestError(
                409, "native_action_unavailable", "no native action pattern"
            )
    except AgentRequestError as exc:
        if user32 is not None and exc.code == "delivery_uncertain":
            # The action may have reached this app, so later keys belong there.
            _KEY_TARGET["process"] = target_process
        raise
    except Exception as exc:  # noqa: BLE001
        raise AgentRequestError(
            409, "native_action_failed", "native UIA action failed"
        ) from exc
    if user32 is not None:
        _KEY_TARGET["process"] = target_process
    return {
        "status": "ok",
        "candidate_count": 1,
        "receipt": _delivery_receipt(
            delivered,
            native=True,
            target_fingerprint=candidate["fingerprint"],
        ),
    }


def _hits_target(auto: Any, control: object, candidate: dict[str, Any]) -> bool:
    """Whether the element at the target's own point is the target.

    UI Automation reaches controls that another window covers, or that a
    modal dialog blocks. A native action must only go to a control a person
    could click there, so the element under its point (or one of that
    element's ancestors) must be the target itself. Without a runtime id the
    two cannot be compared and the answer is no.
    """
    target_id = _runtime_id(control)
    if not target_id:
        return False
    x, y = candidate["point"]
    try:
        node: Optional[object] = auto.ControlFromPoint(int(x), int(y))
    except Exception:  # noqa: BLE001 - no hit test, no action
        return False
    for _ in range(_MAX_UIA_DEPTH):
        if node is None:
            return False
        if _runtime_id(node) == target_id:
            return True
        node = _parent(node)
    return False


_BM_CLICK = 0x00F5
_GA_ROOT = 2
_GA_ROOTOWNER = 3
_PUSH_BUTTON_CLASSES = ("button", "windowsforms10.button")


class _User32:
    """The user32 calls the native-action guards make (Windows only)."""

    def __init__(self) -> None:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        self._ctypes = ctypes
        self._wintypes = wintypes
        dll = getattr(ctypes, "WinDLL")("user32", use_last_error=True)
        for name, args, res in (
            ("IsWindow", [wintypes.HWND], wintypes.BOOL),
            ("IsWindowEnabled", [wintypes.HWND], wintypes.BOOL),
            ("IsWindowVisible", [wintypes.HWND], wintypes.BOOL),
            ("GetAncestor", [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            ("GetForegroundWindow", [], wintypes.HWND),
            ("WindowFromPoint", [wintypes.POINT], wintypes.HWND),
            (
                "GetClassNameW",
                [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int],
                ctypes.c_int,
            ),
            (
                "PostMessageW",
                [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM],
                wintypes.BOOL,
            ),
            ("GetWindow", [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            (
                "GetWindowThreadProcessId",
                [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)],
                wintypes.DWORD,
            ),
            (
                "GetWindowRect",
                [wintypes.HWND, ctypes.POINTER(wintypes.RECT)],
                wintypes.BOOL,
            ),
            (
                "GetWindowTextW",
                [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int],
                ctypes.c_int,
            ),
            ("GetSystemMetrics", [ctypes.c_int], ctypes.c_int),
        ):
            fn = getattr(dll, name)
            fn.argtypes = args
            fn.restype = res
        self._dll = dll
        self._enum_proc = getattr(ctypes, "WINFUNCTYPE")(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
        )
        dll.EnumWindows.argtypes = [self._enum_proc, wintypes.LPARAM]
        dll.EnumWindows.restype = wintypes.BOOL
        try:
            dwm = getattr(ctypes, "WinDLL")("dwmapi")
            dwm.DwmGetWindowAttribute.argtypes = [
                wintypes.HWND,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            dwm.DwmGetWindowAttribute.restype = ctypes.c_long
            self._dwm = dwm
        except OSError:
            self._dwm = None

    def is_window(self, hwnd: int) -> bool:
        return bool(self._dll.IsWindow(hwnd))

    def is_enabled(self, hwnd: int) -> bool:
        return bool(self._dll.IsWindowEnabled(hwnd))

    def is_visible(self, hwnd: int) -> bool:
        return bool(self._dll.IsWindowVisible(hwnd))

    def ancestor(self, hwnd: int, flag: int) -> int:
        return int(self._dll.GetAncestor(hwnd, flag) or 0)

    def foreground(self) -> int:
        return int(self._dll.GetForegroundWindow() or 0)

    def window_from_point(self, x: int, y: int) -> int:
        return int(self._dll.WindowFromPoint(self._wintypes.POINT(x, y)) or 0)

    def class_name(self, hwnd: int) -> str:
        buffer = self._ctypes.create_unicode_buffer(256)
        self._dll.GetClassNameW(hwnd, buffer, 256)
        return buffer.value

    def post(self, hwnd: int, message: int) -> bool:
        return bool(self._dll.PostMessageW(hwnd, message, 0, 0))

    def top_level_windows(self) -> list[int]:
        """Every top-level window, topmost first (EnumWindows is z-order)."""
        found: list[int] = []

        def collect(hwnd, _param):
            found.append(int(hwnd or 0))
            return len(found) < 4096

        self._dll.EnumWindows(self._enum_proc(collect), 0)
        return [hwnd for hwnd in found if hwnd]

    def owner(self, hwnd: int) -> int:
        return int(self._dll.GetWindow(hwnd, 4) or 0)  # GW_OWNER

    def pid_of(self, hwnd: int) -> int:
        pid = self._wintypes.DWORD()
        self._dll.GetWindowThreadProcessId(hwnd, self._ctypes.byref(pid))
        return int(pid.value)

    def rect(self, hwnd: int) -> Optional[tuple[int, int, int, int]]:
        """The window's visible frame: DWM's extended frame bounds, which
        leave out the invisible resize border GetWindowRect includes."""
        r = self._wintypes.RECT()
        if self._dwm is not None and (
            self._dwm.DwmGetWindowAttribute(
                hwnd, 9, self._ctypes.byref(r), self._ctypes.sizeof(r)
            )
            == 0
        ):
            return (int(r.left), int(r.top), int(r.right), int(r.bottom))
        if not self._dll.GetWindowRect(hwnd, self._ctypes.byref(r)):
            return None
        return (int(r.left), int(r.top), int(r.right), int(r.bottom))

    def outer_rect(self, hwnd: int) -> Optional[tuple[int, int, int, int]]:
        """Everything the window may paint: GetWindowRect joined with the
        visible frame (a self-drawn frame can paint into the border DWM
        leaves out)."""
        r = self._wintypes.RECT()
        frame = self.rect(hwnd)
        if not self._dll.GetWindowRect(hwnd, self._ctypes.byref(r)):
            return frame
        outer = (int(r.left), int(r.top), int(r.right), int(r.bottom))
        if frame is None:
            return outer
        return (
            min(outer[0], frame[0]),
            min(outer[1], frame[1]),
            max(outer[2], frame[2]),
            max(outer[3], frame[3]),
        )

    def per_monitor_dpi(self) -> bool:
        """Put this thread in per-monitor-v2 DPI awareness, so window rects
        and points are physical pixels like the screenshot's."""
        return bool(self._dll.SetThreadDpiAwarenessContext(self._ctypes.c_void_p(-4)))

    def title(self, hwnd: int) -> str:
        buffer = self._ctypes.create_unicode_buffer(512)
        self._dll.GetWindowTextW(hwnd, buffer, 512)
        return buffer.value

    def virtual_origin(self) -> tuple[int, int]:
        """Top-left of the virtual desktop (SM_XVIRTUALSCREEN and
        SM_YVIRTUALSCREEN): negative when a monitor sits left of or above
        the primary. The screenshot (mss ``monitors[0]``) starts there."""
        return (
            int(self._dll.GetSystemMetrics(76)),
            int(self._dll.GetSystemMetrics(77)),
        )

    def is_cloaked(self, hwnd: int) -> Optional[bool]:
        """A cloaked window (another virtual desktop, a suspended UWP app) is
        'visible' to IsWindowVisible but not on screen. None: unknown."""
        if self._dwm is None:
            return None
        value = self._ctypes.c_int(0)
        result = self._dwm.DwmGetWindowAttribute(
            hwnd, 14, self._ctypes.byref(value), self._ctypes.sizeof(value)
        )
        if result != 0:
            return None
        return value.value != 0


#: Replaced in tests; Windows builds the real binding.
_user32_factory: Callable[[], Any] = _User32


def _window_handle(control: object) -> int:
    """The control's own window handle, or the nearest ancestor's."""
    node: Optional[object] = control
    for _ in range(_MAX_UIA_DEPTH):
        if node is None:
            break
        hwnd = _control_value(node, "NativeWindowHandle", 0)
        if isinstance(hwnd, int) and hwnd:
            return hwnd
        node = _parent(node)
    return 0


def _window_guard(user32: Any, hwnd: int, point: tuple[int, int]) -> None:
    """Refuse a native action that the target's window could not take.

    Checked with Win32 because UI Automation's own hit test passes through
    windows that are still loading (seen live with an auxiliary window over the app):
    the window under the point must belong to the target's top-level
    window, and that window and the target's must be enabled. A window a
    modal dialog has disabled would drop the action without a word.
    """
    if not hwnd or not user32.is_window(hwnd):
        raise AgentRequestError(
            409, "stale_target", "UIA target changed after resolution"
        )
    root = user32.ancestor(hwnd, _GA_ROOT) or hwnd
    if not user32.is_enabled(hwnd) or not user32.is_enabled(root):
        raise AgentRequestError(
            409, "target_blocked", "the UIA target's window is not accepting input"
        )
    under = user32.window_from_point(int(point[0]), int(point[1]))
    if not under or (user32.ancestor(under, _GA_ROOT) or under) != root:
        raise AgentRequestError(
            409,
            "target_obscured",
            "another window or dialog is over the UIA target",
        )


def _is_push_button(user32: Any, hwnd: int) -> bool:
    name = user32.class_name(hwnd).casefold()
    return name == "button" or name.startswith(_PUSH_BUTTON_CLASSES[1])


def _post_button_click(user32: Any, hwnd: int) -> None:
    """Click a Win32 or WinForms push button by posting it ``BM_CLICK``.

    This is the message UI Automation's own Win32 button provider sends for
    Invoke, but posted: the click runs in the app's message loop and this
    returns at once, so a click handler that opens a modal dialog cannot hold
    the agent inside a call. Only a visible push button whose top-level
    window is the foreground one gets it (Windows documents that BM_CLICK
    can be dropped by an inactive dialog). The receipt is ``win32_bm_click``:
    the message was queued, and the outcome is for the run's checks.
    """
    if not user32.is_visible(hwnd):
        raise AgentRequestError(
            409, "target_obscured", "the UIA target's window is not visible"
        )
    owner = user32.ancestor(hwnd, _GA_ROOTOWNER) or hwnd
    foreground = user32.foreground()
    if (
        not foreground
        or (user32.ancestor(foreground, _GA_ROOTOWNER) or foreground) != owner
    ):
        raise AgentRequestError(
            409, "target_blocked", "the UIA target's window is not in front"
        )
    if not user32.post(hwnd, _BM_CLICK):
        raise AgentRequestError(409, "native_action_failed", "native UIA action failed")


def _invoke_off_thread(locator: dict[str, Any], fingerprint: str) -> None:
    """Invoke the exact resolved control without waiting on a modal loop.

    UIA elements belong to the thread that found them, so a worker thread
    resolves the locator again and invokes only the control with the same
    fingerprint, after hit-testing it again. A call still inside the provider
    after ``_INVOKE_RETURN_S`` is reported as an uncertain delivery (HTTP 503):
    a modal loop and a hung app look the same from here. A failed or
    mismatched resolution raises before any input.
    """
    state: dict[str, Any] = {}
    started = threading.Event()
    finished = threading.Event()

    def work() -> None:
        try:
            import uiautomation as auto  # noqa: PLC0415 - Windows-only, lazy

            with auto.UIAutomationInitializerInThread():
                found, truncated = _find_candidates(locator, auto)
                if (
                    len(found) != 1
                    or truncated
                    or not hmac.compare_digest(fingerprint, found[0][1]["fingerprint"])
                ):
                    state["error"] = "stale_target"
                    return
                control, candidate = found[0]
                if not _hits_target(auto, control, candidate):
                    state["error"] = "target_obscured"
                    return
                pattern = control.GetInvokePattern()
                started.set()
                pattern.Invoke()
                state["returned"] = True
        except Exception as exc:  # noqa: BLE001 - reported below
            state["error"] = type(exc).__name__
        finally:
            started.set()
            finished.set()

    threading.Thread(target=work, name="uia-invoke", daemon=True).start()
    if not started.wait(_INVOKE_START_S):
        raise AgentRequestError(
            503, "uia_unavailable", "UI Automation did not resolve the target"
        )
    finished.wait(_INVOKE_RETURN_S)
    error = state.get("error")
    if error == "stale_target":
        raise AgentRequestError(
            409, "stale_target", "UIA target changed after resolution"
        )
    if error == "target_obscured":
        raise AgentRequestError(
            409, "target_obscured", "another window or dialog is over the UIA target"
        )
    if error is None and not state.get("returned"):
        # Still inside the provider: a modal loop, or an app that is not
        # answering. The two look the same from here, so this is not a
        # delivery the agent can vouch for.
        raise AgentRequestError(
            503, "delivery_uncertain", "the UIA invoke has not returned"
        )
    if error is not None:
        raise AgentRequestError(409, "native_action_failed", "native UIA action failed")


_MAX_OWNER_CHAIN = 32
_WINDOW_OPERATIONS = frozenset({"window-root-at", "window-bounds", "owned-window-over"})


def _intersects(
    rect: tuple[int, int, int, int], region: tuple[int, int, int, int]
) -> bool:
    left, top, right, bottom = rect
    x, y, w, h = region
    return left < x + w and x < right and top < y + h and y < bottom


def _window_operation(
    operation: str, payload: dict[str, Any], user32: Any
) -> dict[str, Any]:
    """Win32 window facts for repair: the top-level window at a point, and
    whether a window the app itself owns now sits over a region.

    ``owned-window-over`` walks the live top-level windows from the top down
    to the captured window and answers with a window only when all of this
    holds: no visible window of another process, and none of the captured
    process that its owner chain does not tie to the captured window, meets
    the region anywhere above the captured window; and an owned window meets
    the region (its visible frame, not the resize border). The topmost such
    window is the answer, with its visible frame as ``region``
    ``[x, y, w, h]``. A 1x1 region asks about one point. Whether the covered part hides anything that
    matters is for the caller, which still sees the uncovered part.
    A captured window that is gone or changed process, a cloak state that
    cannot be read for one of the app's windows, and anything else answer
    ``None``.
    """
    if not user32.per_monitor_dpi():
        raise AgentRequestError(
            503, "uia_unavailable", "per-monitor DPI awareness is unavailable"
        )
    if operation == "window-root-at":
        data = _exact_object(payload, required=frozenset({"x", "y"}), label=operation)
        hit = user32.window_from_point(
            _bounded_int(data["x"], "x"), _bounded_int(data["y"], "y")
        )
        root = user32.ancestor(hit, _GA_ROOT) if hit else 0
        if not root or not user32.is_window(root):
            return {"status": "ok", "window": None}
        # The verified target's window is the foreground app's; anything else
        # (a topmost window that slid over the point) is not a capture.
        foreground = user32.foreground()
        front = (
            (user32.ancestor(foreground, _GA_ROOTOWNER) or foreground)
            if foreground
            else 0
        )
        if not front or (user32.ancestor(root, _GA_ROOTOWNER) or root) != front:
            return {"status": "ok", "window": None}
        return {
            "status": "ok",
            "window": {"hwnd": root, "pid": user32.pid_of(root)},
        }
    if operation == "window-bounds":
        data = _exact_object(
            payload, required=frozenset({"hwnd", "pid"}), label=operation
        )
        hwnd, pid = data["hwnd"], data["pid"]
        if any(
            not isinstance(v, int) or isinstance(v, bool) or v <= 0 for v in (hwnd, pid)
        ):
            raise AgentRequestError(400, "invalid_schema", "hwnd and pid required")
        if (
            not user32.is_window(hwnd)
            or user32.pid_of(hwnd) != pid
            or not user32.is_visible(hwnd)
        ):
            return {"status": "ok", "window": None}
        rect = user32.rect(hwnd)
        if rect is None or rect[2] <= rect[0] or rect[3] <= rect[1]:
            return {"status": "ok", "window": None}
        # The caller crops the screenshot at these bounds as pixels. That
        # holds only when the virtual desktop starts at (0, 0); with a monitor
        # left of or above the primary the crop would be offset, so answer
        # None (and the caller reads the whole screen). Unknown is None too.
        origin = getattr(user32, "virtual_origin", None)
        try:
            at_zero = callable(origin) and tuple(origin()) == (0, 0)
        except Exception:  # noqa: BLE001 - unknown origin is no frame
            at_zero = False
        if not at_zero:
            return {"status": "ok", "window": None}
        # The frame bounds the whole form only if every window the app shows
        # sits inside it: a dialog or second window of the app that reaches
        # outside the frame (or is on another monitor) answers None, and the
        # caller reads the whole screen.
        for candidate in user32.top_level_windows():
            if candidate == hwnd or user32.pid_of(candidate) != pid:
                continue
            if not user32.is_visible(candidate):
                continue
            cloaked = user32.is_cloaked(candidate)
            if cloaked is None:
                return {"status": "ok", "window": None}
            if cloaked:
                continue
            other = user32.rect(candidate)  # its visible frame, as for hwnd
            if other is None:
                return {"status": "ok", "window": None}
            if other[2] <= other[0] or other[3] <= other[1]:
                continue
            if (
                other[0] < rect[0]
                or other[1] < rect[1]
                or other[2] > rect[2]
                or other[3] > rect[3]
            ):
                return {"status": "ok", "window": None}
        return {
            "status": "ok",
            "window": {
                "hwnd": hwnd,
                "pid": pid,
                # The visible frame (DWM bounds), in screenshot pixels.
                "bounds": [rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1]],
            },
        }
    data = _exact_object(
        payload, required=frozenset({"hwnd", "pid", "region"}), label=operation
    )
    hwnd, pid, region = data["hwnd"], data["pid"], data["region"]
    if (
        not isinstance(hwnd, int)
        or isinstance(hwnd, bool)
        or hwnd <= 0
        or not isinstance(pid, int)
        or isinstance(pid, bool)
        or pid <= 0
        or not isinstance(region, list)
        or len(region) != 4
        or any(isinstance(v, bool) or not isinstance(v, int) for v in region)
        or region[2] <= 0
        or region[3] <= 0
    ):
        raise AgentRequestError(400, "invalid_schema", "hwnd, pid and region required")
    if not user32.is_window(hwnd) or user32.pid_of(hwnd) != pid:
        return {"status": "ok", "window": None}
    box = (region[0], region[1], region[2], region[3])
    owned: Optional[dict[str, Any]] = None
    reached = False
    for candidate in user32.top_level_windows():
        if candidate == hwnd:
            reached = True
            break
        if not user32.is_visible(candidate):
            continue
        same_process = user32.pid_of(candidate) == pid
        cloaked = user32.is_cloaked(candidate)
        if cloaked is None and same_process:
            return {"status": "ok", "window": None}  # cannot tell if it shows
        if cloaked:
            continue
        # Another process's window is measured by everything it may paint;
        # the app's own by its visible frame.
        rect = user32.rect(candidate) if same_process else user32.outer_rect(candidate)
        if rect is None or rect[2] <= rect[0] or rect[3] <= rect[1]:
            continue
        if not _intersects(rect, box):
            continue
        if not same_process:
            return {"status": "ok", "window": None}  # a foreign occluder
        owner = user32.owner(candidate)
        link = owner
        for _ in range(_MAX_OWNER_CHAIN):
            if not link or link == hwnd:
                break
            link = user32.owner(link)
        if link != hwnd:
            return {"status": "ok", "window": None}  # not tied to the capture
        if owned is None:
            owned = {
                "title": user32.title(candidate)[:512] or None,
                "hwnd": candidate,
                "owner_hwnd": owner,
                "pid": pid,
                # Its visible frame (DWM bounds, no shadow), in the region's
                # pixels, so the caller can check what it covers.
                "region": [rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1]],
            }
    if not reached:
        return {"status": "ok", "window": None}  # nothing proves the order
    return {"status": "ok", "window": owned}


#: Control types whose on-screen text is their UIA value: an approval reads
#: the value and leaves their pixels out of the OCR (a caret blinks there).
_FORM_VALUE_TYPES = frozenset({"EditControl", "DocumentControl"})
#: Leaf controls whose on-screen text is their UIA name by convention
#: (labels, buttons), and leaf items whose on-screen text is their UIA value
#: (list and grid cells; their name is often a position such as "first Row
#: 0", so they count only with a value). Both are read and painted out too,
#: so a selection highlight or a focus change cannot change how OCR reads
#: them.
_FORM_NAMED_TYPES = frozenset(
    {
        "TextControl",
        "ButtonControl",
        "CheckBoxControl",
        "RadioButtonControl",
        "TabItemControl",
        "HeaderItemControl",
        "HyperlinkControl",
        "MenuItemControl",
    }
)
_FORM_ITEM_TYPES = frozenset(
    {"ListItemControl", "DataItemControl", "TreeItemControl", "CustomControl"}
)
_MAX_FORM_FIELDS = 512
_TOGGLE_STATES = {0: "off", 1: "on", 2: "indeterminate"}


_UIA_IS_VALUE_PATTERN_AVAILABLE = 30043


_FORM_PROPERTY_NAMES = {
    30041: "toggle",
    30036: "selection_item",
    30043: "value",
    30022: "offscreen",
}
_FORM_PROPERTY_PHASES = {
    "guard_before_lookup": frozenset({"guard_refused"}),
    "lookup": frozenset({"lookup_unavailable", "lookup_error"}),
    "guard_before_query": frozenset({"guard_refused"}),
    "query": frozenset({"query_error"}),
    "guard_after_query": frozenset({"guard_refused"}),
    "result_kind": frozenset({"none", "non_bool"}),
}


def _valid_form_property_detail(value: object) -> bool:
    if type(value) is not dict or set(value) != {"property", "phase", "outcome"}:
        return False
    if any(type(item) is not str for item in value.values()):
        return False
    return value["property"] in _FORM_PROPERTY_NAMES.values() and value[
        "outcome"
    ] in _FORM_PROPERTY_PHASES.get(value["phase"], ())


@dataclass(frozen=True)
class _FormPropertyDetail:
    property: str
    phase: str
    outcome: str

    def payload(self) -> dict[str, str]:
        value = {
            "property": self.property,
            "phase": self.phase,
            "outcome": self.outcome,
        }
        if not _valid_form_property_detail(value):
            raise ValueError("invalid non-content property detail")
        return value


@dataclass(frozen=True)
class _FormBooleanObservation:
    value: Optional[bool]
    detail: Optional[_FormPropertyDetail] = None


def _form_boolean_observation(
    control: object, property_id: int
) -> _FormBooleanObservation:
    """One existing raw-property probe, with closed failure attribution only.

    This never queries again to diagnose an unknown. Each guard/lookup/query
    runs at most once; an already-unknown lookup/result stops immediately,
    except that an unsupported pattern-availability answer asks the raw
    element for that pattern once (``_form_pattern_support``).
    No provider text, type name, exception
    value or representation enters the request-local result.
    """
    name = _FORM_PROPERTY_NAMES.get(property_id) if type(property_id) is int else None
    if name is None:
        return _FormBooleanObservation(None)

    def refused(phase: str, outcome: str) -> _FormBooleanObservation:
        return _FormBooleanObservation(None, _FormPropertyDetail(name, phase, outcome))

    try:
        guard = _native_value_api().require_non_sensitive_structure
        guard(control)
    except Exception:  # noqa: BLE001 - no provider exception data
        return refused("guard_before_lookup", "guard_refused")
    try:
        method = getattr(control, "GetPropertyValueEx", None)
    except Exception:  # noqa: BLE001 - no diagnostic lookup after failure
        return refused("lookup", "lookup_error")
    if not callable(method):
        return refused("lookup", "lookup_unavailable")
    try:
        guard(control)
    except Exception:  # noqa: BLE001 - no raw query after guard refusal
        return refused("guard_before_query", "guard_refused")
    try:
        available = method(property_id, 1)
    except Exception:  # noqa: BLE001 - do not stringify COM/provider errors
        return refused("query", "query_error")
    if type(available) is not bool:
        # A provider that does not support a pattern-availability property
        # (the WinForms proxies answer VT_UNKNOWN) still answers the pattern
        # itself: UIA's GetCurrentPattern returns the pattern exactly when it
        # is supported. Only that exact answer counts; anything else refuses.
        outcome = "none" if available is None else "non_bool"
        if not _native_value_api().is_uia_not_supported(available):
            return refused("result_kind", outcome)
        available = _form_pattern_support(control, property_id, guard)
        if available is None:
            return refused("result_kind", outcome)
    try:
        guard(control)
    except Exception:  # noqa: BLE001 - no post-refusal diagnostic getter
        return refused("guard_after_query", "guard_refused")
    return _FormBooleanObservation(available)


# UIA pattern ids for the availability properties in _FORM_PROPERTY_NAMES.
_FORM_PATTERN_IDS = {30041: 10015, 30036: 10010, 30043: 10002}


def _form_pattern_support(
    control: object, property_id: int, guard: Callable[[object], None]
) -> Optional[bool]:
    """Whether the control supports the pattern, or None when not answerable."""
    pattern_id = _FORM_PATTERN_IDS.get(property_id)
    if pattern_id is None:
        return None
    try:
        # The raw IUIAutomationElement, not uiautomation's GetPattern, which
        # turns a COM error into the same None as an unsupported pattern.
        guard(control)
        method = getattr(getattr(control, "Element", None), "GetCurrentPattern", None)
        if not callable(method):
            return None
        guard(control)
        pattern = method(pattern_id)
        guard(control)
        # comtypes answers a NULL interface pointer for an unsupported pattern.
        return _native_value_api().pattern_presence(pattern)
    except Exception:  # noqa: BLE001 - no provider exception data
        return None


def _form_boolean_property(control: object, property_id: int) -> Optional[bool]:
    """An exact supported boolean, or unknown; never default or absence."""
    return _form_boolean_observation(control, property_id).value


def _form_exposes_value(control: object) -> Optional[bool]:
    return _form_boolean_property(control, _UIA_IS_VALUE_PATTERN_AVAILABLE)


def _form_field_value(control: object, identity: Callable[[], Optional[str]]) -> Any:
    """A complete identity-bound value; partial/unsupported sources refuse."""
    return _native_value_api().observe_complete_value(control, identity=identity)


def _form_value_identity(
    control: object, window: object, hwnd: int, scope: Callable[[], bool], auto: Any
) -> Optional[str]:
    """Fresh immutable field/window scope, including ancestry and geometry."""
    try:
        if not scope() or _control_value(window, "NativeWindowHandle", None) != hwnd:
            return None
        pid = _control_value(window, "ProcessId", None)
        root_id, field_id = _runtime_id(window), _runtime_id(control)
        if (
            not root_id
            or not field_id
            or not isinstance(pid, int)
            or isinstance(pid, bool)
        ):
            return None
        if _control_value(control, "ProcessId", None) != pid:
            return None
        live_window = auto.ControlFromHandle(hwnd)
        live_control = auto.ControlFromHandle(
            _control_value(control, "NativeWindowHandle", 0)
        )
        if (
            live_window is None
            or live_control is None
            or _runtime_id(live_window) != root_id
            or _runtime_id(live_control) != field_id
            or _bounds(live_control) != _bounds(control)
            or _control_value(live_control, "ControlTypeName", None)
            != _control_value(control, "ControlTypeName", None)
        ):
            return None
        chain = []
        node = live_control
        for _ in range(_MAX_UIA_DEPTH):
            runtime = _runtime_id(node)
            if not runtime or _control_value(node, "ProcessId", None) != pid:
                return None
            chain.append(runtime)
            if runtime == root_id:
                break
            node = node.GetParentControl()
        else:
            return None
        bounds = _bounds(control)
        if bounds is None or _control_value(control, "IsOffscreen", None) is not False:
            return None
        return hashlib.sha256(
            json.dumps(
                [
                    hwnd,
                    pid,
                    chain,
                    bounds,
                    _control_value(control, "ControlTypeName", None),
                ],
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
    except Exception:  # noqa: BLE001 - a missing scope is never complete
        return None


#: Windowless elements whose ValuePattern may say editable and still enter
#: the approval digest (WinForms reports a read-only DataGridView's cells as
#: editable). Never an Edit, Document or ComboBox, nor anything with a window.
_WINDOWLESS_CELL_TYPES = frozenset(
    {"DataItemControl", "ListItemControl", "HeaderControl", "HeaderItemControl"}
)
_CELL_CONTAINER_TYPES = frozenset({"DataGridControl", "ListControl", "TableControl"})


def _windowless_cell_in_scope(
    control: object, window: object, structural: bool
) -> bool:
    """Whether an editable-flagged windowless value may be digest evidence.

    A grid or list cell or header, read by its structural path, whose first
    ancestor with a RuntimeId is a grid, list or table; or the window's own
    title bar. Anything else must say read-only. The value only adds change
    detection to the approval digest: it is never complete, never read-back
    evidence, and read-back, not the digest, verifies what a save wrote.
    """

    def read() -> bool:
        control_type = _control_value(control, "ControlTypeName", None)
        if control_type == "TitleBarControl":
            parent = control.GetParentControl()  # type: ignore[attr-defined]
            root = _raw_runtime(window)
            return not structural and bool(root) and _raw_runtime(parent) == root
        if not structural or control_type not in _WINDOWLESS_CELL_TYPES:
            return False
        node: Any = control
        for _ in range(_MAX_UIA_DEPTH):
            node = node.GetParentControl()
            if node is None:
                return False
            runtime = _raw_runtime(node)
            if runtime is None:
                return False
            if runtime:
                return (
                    _control_value(node, "ControlTypeName", None)
                    in _CELL_CONTAINER_TYPES
                )
        return False

    # An unknown scope keeps read-only required.
    return _probe(read) is True


def _raw_runtime(control: object) -> Optional[tuple[int, ...]]:
    """The provider's RuntimeId exactly: a tuple (possibly empty), or None.

    Unlike :func:`_runtime_id`, an unreadable or malformed answer is None,
    never an empty RuntimeId, so a read failure cannot select the structural
    path.
    """
    value = _probe(lambda: getattr(control, "GetRuntimeId")())
    if isinstance(value, _NotChecked):
        # Unreadable is not empty.
        return None
    if not isinstance(value, (tuple, list)) or len(value) > 64:
        return None
    if any(type(item) is not int for item in value):
        return None
    return tuple(value)


def _child_index(parent: object, node: object, auto: Any) -> Optional[int]:
    """The one position of ``node`` among ``parent``'s children, or None."""

    def read() -> list[int]:
        same = auto.ControlsAreSame
        children = list(parent.GetChildren())  # type: ignore[attr-defined]
        return [i for i, child in enumerate(children) if same(child, node)]

    matches = _probe(read)
    if isinstance(matches, _NotChecked):
        # An unknown position is no path.
        return None
    return matches[0] if len(matches) == 1 else None


def _form_windowless_path(
    control: object, window: object, hwnd: int, scope: Callable[[], bool], auto: Any
) -> Optional[str]:
    """Fresh structural path of a windowless control with no RuntimeId.

    WinForms gives DataGridView cells and column headers an empty RuntimeId,
    so they cannot be bound the way :func:`_form_windowless_identity` binds
    a control. Each node from the control up to the bound window contributes
    its RuntimeId when it has one, else its control type, bounds and its one
    index among its parent's children. The path must reach an ancestor with
    a real RuntimeId and end at the bound window (hwnd and process). The
    caller re-reads it before and after each value read; any difference
    (a scroll, a resize, a new row) refuses.

    Limit: a provider that swaps in another element with the same type,
    bounds and index reads as the same path. This binding serves only the
    approval digest's change detection (``uia_only_structural``); it is
    never used for actions, focus, read-back, edit baselines or VERIFIED.
    """

    def read() -> Optional[str]:
        if not scope() or _control_value(window, "NativeWindowHandle", None) != hwnd:
            return None
        if not _native_value_api().has_no_native_window(control):
            return None
        pid = _control_value(window, "ProcessId", None)
        root_id = _raw_runtime(window)
        if not root_id or not isinstance(pid, int) or isinstance(pid, bool):
            return None
        if _raw_runtime(control) != ():
            return None
        path: list[Any] = []
        anchored = False
        node: Any = control
        for _ in range(_MAX_UIA_DEPTH):
            if _control_value(node, "ProcessId", None) != pid:
                return None
            runtime = _raw_runtime(node)
            if runtime is None:
                return None
            if runtime == root_id:
                path.append(["window", list(runtime)])
                break
            parent = node.GetParentControl()
            if parent is None:
                return None
            if runtime:
                anchored = anchored or node is not control
                path.append(["runtime", list(runtime)])
            else:
                index = _child_index(parent, node, auto)
                node_bounds = _bounds(node)
                node_type = _control_value(node, "ControlTypeName", None)
                if index is None or node_bounds is None or not node_type:
                    return None
                path.append(["path", node_type, node_bounds, index])
            node = parent
        else:
            return None
        if not anchored:
            return None
        bounds = _bounds(control)
        if bounds is None or _control_value(control, "IsOffscreen", None) is not False:
            return None
        return hashlib.sha256(
            json.dumps(
                [
                    "windowless-structural",
                    hwnd,
                    pid,
                    path,
                    bounds,
                    _control_value(control, "ControlTypeName", None),
                ],
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

    # A missing scope is never complete.
    result = _probe(read)
    return None if isinstance(result, _NotChecked) else result


def _form_windowless_identity(
    control: object, window: object, hwnd: int, scope: Callable[[], bool]
) -> Optional[str]:
    """Fresh scope of a control with no window of its own, or None.

    The same scope :func:`_form_value_identity` binds (the bound window, the
    process, the RuntimeId chain up to the window, geometry, type, on
    screen), except that the control cannot be reopened from its own handle:
    it must have none. A control with a handle is not windowless and gets
    no answer here.
    """

    def read() -> Optional[str]:
        if not scope() or _control_value(window, "NativeWindowHandle", None) != hwnd:
            return None
        if not _native_value_api().has_no_native_window(control):
            return None
        pid = _control_value(window, "ProcessId", None)
        root_id, field_id = _runtime_id(window), _runtime_id(control)
        if (
            not root_id
            or not field_id
            or not isinstance(pid, int)
            or isinstance(pid, bool)
            or _control_value(control, "ProcessId", None) != pid
        ):
            return None
        chain = []
        node: Any = control
        for _ in range(_MAX_UIA_DEPTH):
            runtime = _runtime_id(node)
            if not runtime or _control_value(node, "ProcessId", None) != pid:
                return None
            chain.append(runtime)
            if runtime == root_id:
                break
            node = node.GetParentControl()
        else:
            return None
        bounds = _bounds(control)
        if bounds is None or _control_value(control, "IsOffscreen", None) is not False:
            return None
        return hashlib.sha256(
            json.dumps(
                [
                    "windowless",
                    hwnd,
                    pid,
                    chain,
                    bounds,
                    _control_value(control, "ControlTypeName", None),
                ],
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

    # A missing scope is never complete.
    result = _probe(read)
    return None if isinstance(result, _NotChecked) else result


@dataclass(frozen=True)
class _FormStateObservation:
    complete: bool
    state: Optional[str]
    reason: Optional[str] = None
    detail: Optional[_FormPropertyDetail] = None


def _form_field_state(control: object) -> _FormStateObservation:
    """Known absent patterns differ from unknown, with first-refusal detail."""

    def read(capability: str, attribute: str) -> Any:
        # A structural guard can inspect availability, never a toggle or
        # selection value. Keep the full guard adjacent to each state read.
        guard = _native_value_api().require_non_sensitive_value
        guard(control)
        method = _control_value(control, capability, None)
        guard(control)
        if not callable(method):
            raise ValueError("state pattern unavailable")
        pattern = method()
        guard(control)
        value = getattr(pattern, attribute, None)
        guard(control)
        return value

    try:
        toggle_probe = _form_boolean_observation(control, 30041)
        if toggle_probe.value is None:
            return _FormStateObservation(
                False, None, "state_capability_unknown", toggle_probe.detail
            )
        selection_probe = _form_boolean_observation(control, 30036)
        if selection_probe.value is None:
            return _FormStateObservation(
                False, None, "state_capability_unknown", selection_probe.detail
            )
        toggle, selection = toggle_probe.value, selection_probe.value
        if toggle and selection:
            return _FormStateObservation(False, None, "composite_state_unrepresented")

        def recheck() -> tuple[bool, Optional[_FormPropertyDetail]]:
            for property_id, expected in ((30041, toggle), (30036, selection)):
                current = _form_boolean_observation(control, property_id)
                if current.value is None:
                    return False, current.detail
                if current.value != expected:
                    return False, None
            return True, None

        if toggle:
            value = read("GetTogglePattern", "ToggleState")
            if type(value) is not int or value not in _TOGGLE_STATES:
                return _FormStateObservation(False, None, "toggle_state_unavailable")
            complete, detail = recheck()
            if not complete:
                return _FormStateObservation(
                    False, None, "state_capability_changed", detail
                )
            return _FormStateObservation(True, _TOGGLE_STATES[value])
        if selection:
            value = read("GetSelectionItemPattern", "IsSelected")
            if type(value) is not bool:
                return _FormStateObservation(False, None, "selection_state_unavailable")
            complete, detail = recheck()
            if not complete:
                return _FormStateObservation(
                    False, None, "state_capability_changed", detail
                )
            return _FormStateObservation(True, "selected" if value else "unselected")
        complete, detail = recheck()
        return _FormStateObservation(
            complete, None, None if complete else "state_capability_changed", detail
        )
    except Exception:  # noqa: BLE001 - non-boolean failures have no property detail
        return _FormStateObservation(False, None, "state_observation_unavailable")


def _rect(bounds: list[int]) -> list[int]:
    return [bounds[0], bounds[1], bounds[2] - bounds[0], bounds[3] - bounds[1]]


FORM_REFUSAL_SCHEMA = "openadapt.native-form-projection-refusal/v2"
_FORM_VALUE_REFUSAL_REASONS = frozenset(
    {
        "value_unavailable",
        "value_proof_unavailable",
        "required_value_unavailable",
        "native_api_unavailable",
        "native_window_unavailable_or_not_unicode",
        "native_owner_unavailable",
        "native_text_timeout_or_failure",
        "value_exceeds_limit",
        "native_owner_changed",
        "native_extent_or_copy_incomplete",
        "bound_identity_unavailable",
        "native_identity_unavailable",
        "native_owner_disagreement",
        "value_observation_deadline",
        "password_or_password_status_unavailable",
        "not_editable_value_control",
        "read_only_or_read_only_status_unavailable",
        "value_pattern_unavailable",
        "value_readability_changed",
        "value_observation_changed",
        "provider_native_value_disagreement",
        "value_observation_unavailable",
        "value_identity_changed",
        "windowless_identity_unavailable",
        "value_not_read_only",
    }
)
# One closed model binds reason to its stage/channel. No free-text diagnostic
# slot or provider exception can cross this boundary.
_FORM_REFUSAL_MODEL = {
    ("frame", "window"): frozenset({"window_unavailable"}),
    ("owned_windows", "window"): frozenset(
        {"owned_window_present", "owned_window_inventory_unavailable"}
    ),
    ("uia_setup", "uia"): frozenset({"uia_unavailable", "root_unavailable"}),
    ("traversal", "children"): frozenset({"children_unavailable"}),
    ("traversal", "limits"): frozenset({"node_limit", "field_limit", "depth_limit"}),
    ("observation", "visibility"): frozenset({"visibility_unknown"}),
    ("observation", "geometry"): frozenset({"geometry_unavailable"}),
    ("observation", "control_type"): frozenset({"control_type_unavailable"}),
    ("observation", "state"): frozenset(
        {
            "state_capability_unknown",
            "composite_state_unrepresented",
            "toggle_state_unavailable",
            "selection_state_unavailable",
            "state_capability_changed",
            "state_observation_unavailable",
        }
    ),
    ("observation", "value_capability"): frozenset({"value_capability_unknown"}),
    ("observation", "value"): _FORM_VALUE_REFUSAL_REASONS,
    ("observation", "value_identity"): frozenset(
        {"value_identity_unavailable", "value_identity_changed"}
    ),
    ("observation", "caption"): frozenset(
        {"caption_unavailable", "caption_capability_changed"}
    ),
    ("final_scope", "window"): frozenset({"final_window_unavailable"}),
}
_FORM_REFUSAL_MODEL = {
    key: reasons | {"projection_unavailable"}
    for key, reasons in _FORM_REFUSAL_MODEL.items()
}
_FORM_REFUSAL_REASONS = frozenset().union(*_FORM_REFUSAL_MODEL.values())
_FORM_PROPERTY_DETAIL_SCOPE = {
    ("observation", "visibility", "visibility_unknown"): frozenset({"offscreen"}),
    ("observation", "state", "state_capability_unknown"): frozenset(
        {"toggle", "selection_item"}
    ),
    ("observation", "state", "state_capability_changed"): frozenset(
        {"toggle", "selection_item"}
    ),
    ("observation", "value_capability", "value_capability_unknown"): frozenset(
        {"value"}
    ),
    ("observation", "caption", "caption_capability_changed"): frozenset({"value"}),
}


# Do not export the legacy unversioned validator: a client must import the
# parser schema it actually implements, not silently borrow a newer/older one
# from a separately replaced local server module.
def valid_form_projection_refusal_v2(
    payload: object, *, window: Optional[tuple[int, int]] = None
) -> bool:
    """Closed non-content receipt. It cannot authorize a projection or retry."""
    if type(payload) is not dict or set(payload) != {
        "schema",
        "stage",
        "channel",
        "reason",
        "ordinal",
        "window",
        "detail",
    }:
        return False
    if type(payload["schema"]) is not str or payload["schema"] != FORM_REFUSAL_SCHEMA:
        return False
    if any(type(payload[key]) is not str for key in ("stage", "channel", "reason")):
        return False
    allowed = _FORM_REFUSAL_MODEL.get((payload["stage"], payload["channel"]))
    if allowed is None or payload["reason"] not in allowed:
        return False
    detail = payload["detail"]
    if detail is not None:
        if not _valid_form_property_detail(detail):
            return False
        if detail["property"] not in _FORM_PROPERTY_DETAIL_SCOPE.get(
            (payload["stage"], payload["channel"], payload["reason"]), ()
        ):
            return False
    ordinal = payload["ordinal"]
    if ordinal is not None and (
        type(ordinal) is not int or not 0 <= ordinal <= _MAX_UIA_NODES + 1
    ):
        return False
    framed = payload["window"]
    if framed is not None:
        if (
            type(framed) is not dict
            or set(framed) != {"hwnd", "pid"}
            or any(
                type(framed[key]) is not int or framed[key] <= 0
                for key in ("hwnd", "pid")
            )
        ):
            return False
        if window is not None and (framed["hwnd"], framed["pid"]) != window:
            return False
    return True


@dataclass(frozen=True)
class _FormProjectionRefusal:
    stage: str
    channel: str
    reason: str
    ordinal: Optional[int] = None
    detail: Optional[_FormPropertyDetail] = None

    def payload(self, window: Optional[tuple[int, int]] = None) -> dict[str, Any]:
        # Never serialize controls, provider errors, names or partial fields.
        value = {
            "schema": FORM_REFUSAL_SCHEMA,
            "stage": self.stage,
            "channel": self.channel,
            "reason": self.reason,
            "ordinal": self.ordinal,
            "detail": self.detail.payload() if self.detail is not None else None,
            "window": {"hwnd": window[0], "pid": window[1]}
            if window is not None
            else None,
        }
        if not valid_form_projection_refusal_v2(value):
            raise ValueError("invalid non-content projection refusal")
        return value


@dataclass(frozen=True)
class _FormProjectionObservation:
    fields: Optional[list[dict[str, Any]]]
    refusal: Optional[_FormProjectionRefusal] = None


def _form_refused(
    stage: str,
    channel: str,
    reason: object,
    ordinal: Optional[int] = None,
    detail: Optional[_FormPropertyDetail] = None,
) -> _FormProjectionObservation:
    # Only enum values cross the wire. Do not str/repr an unknown reason, even
    # if a provider injected its exception into an incomplete observation.
    fixed = (
        reason
        if type(reason) is str
        and reason in _FORM_REFUSAL_MODEL.get((stage, channel), ())
        else "projection_unavailable"
    )
    return _FormProjectionObservation(
        None, _FormProjectionRefusal(stage, channel, fixed, ordinal, detail)
    )


def _form_unavailable(
    refusal: _FormProjectionRefusal, window: Optional[tuple[int, int]] = None
) -> dict[str, Any]:
    return {
        "status": "ok",
        "window": None,
        "fields": [],
        "refusal": refusal.payload(window),
    }


def _window_form_fields(
    auto: Any, hwnd: int, scope: Callable[[], bool]
) -> _FormProjectionObservation:
    """The window's controls whose text UIA reads, in tree order.

    Each entry is ``{"kind", "rect": [x, y, w, h], "text", "state"}``:

    - ``title_bar``, with the window's title;
    - ``edit``, a text field with its value;
    - ``text``, a leaf label or button with its value or name, or a leaf
      list or grid cell with its value, and ``state`` its toggle or
      selection state;
    - ``value``, a complete container value whose pixels stay visible;
    - ``state``, a container (a grid row) whose selection state UIA reads:
      it carries no text and its pixels stay in the caller's OCR read.

    Value-backed entries include independent complete-value proof, including
    empty values. Missing proof refuses the entire projection; OCR is not an
    alternative for a hidden suffix. Off-screen controls are left out.
    An unavailable observation carries only a request-local closed refusal;
    partial fields are discarded. No diagnostic getter runs after refusal.
    """
    from_handle = getattr(auto, "ControlFromHandle", None)
    if not callable(from_handle):
        return _form_refused("uia_setup", "uia", "root_unavailable")
    try:
        window = from_handle(hwnd)
    except Exception:  # noqa: BLE001 - provider failure is no answer
        return _form_refused("uia_setup", "uia", "root_unavailable")
    if window is None:
        return _form_refused("uia_setup", "uia", "root_unavailable")
    guard = _native_value_api().require_non_sensitive_structure
    try:
        guard(window)
        title = " ".join(str(_control_value(window, "Name", "") or "").split())
        guard(window)
    except Exception:  # noqa: BLE001 - no sensitive/unknown name preview
        return _form_refused("observation", "caption", "caption_unavailable", 0)
    fields: list[dict[str, Any]] = []

    def children_of(control: Any) -> list[Any]:
        # The general preview helper treats a provider error as no children.
        # Here that could make a container look like a leaf and hide text we
        # never read, so an incomplete walk must refuse the projection.
        return list(control.GetChildren())

    try:
        stack: list[tuple[Any, int]] = [(c, 1) for c in reversed(children_of(window))]
    except Exception:  # noqa: BLE001 - incomplete UIA is no projection
        return _form_refused("traversal", "children", "children_unavailable", 0)
    visited = 0
    while stack:
        control, depth = stack.pop()
        visited += 1
        if visited > _MAX_UIA_NODES:
            return _form_refused("traversal", "limits", "node_limit", visited)
        if len(fields) > _MAX_FORM_FIELDS:
            return _form_refused("traversal", "limits", "field_limit", visited)
        control_type = _control_value(control, "ControlTypeName", None)
        bounds = _bounds(control)
        visibility = _form_boolean_observation(control, 30022)
        offscreen = visibility.value
        if offscreen is None:
            return _form_refused(
                "observation",
                "visibility",
                "visibility_unknown",
                visited,
                visibility.detail,
            )
        on_screen = not offscreen
        if on_screen and bounds is None:
            return _form_refused(
                "observation", "geometry", "geometry_unavailable", visited
            )
        if on_screen and (not isinstance(control_type, str) or not control_type):
            return _form_refused(
                "observation", "control_type", "control_type_unavailable", visited
            )
        try:
            children = children_of(control)
        except Exception:  # noqa: BLE001 - an unknown subtree is not a leaf
            return _form_refused(
                "traversal", "children", "children_unavailable", visited
            )
        state = None
        exposes = False
        if on_screen:
            observed_state = _form_field_state(control)
            if not observed_state.complete:
                return _form_refused(
                    "observation",
                    "state",
                    observed_state.reason,
                    visited,
                    observed_state.detail,
                )
            state = observed_state.state
            value_probe = _form_boolean_observation(
                control, _UIA_IS_VALUE_PATTERN_AVAILABLE
            )
            capability = value_probe.value
            if capability is None:
                return _form_refused(
                    "observation",
                    "value_capability",
                    "value_capability_unknown",
                    visited,
                    value_probe.detail,
                )
            exposes = capability

        def identity(c: object = control) -> Optional[str]:
            return _form_value_identity(c, window, hwnd, scope, auto)

        def append_state() -> None:
            if state is not None and bounds is not None and on_screen:
                fields.append(
                    {
                        "kind": "state",
                        "rect": _rect(bounds),
                        "text": "",
                        "state": state,
                        "value_proof": None,
                        "value_identity": None,
                    }
                )

        if (
            on_screen
            and exposes
            and bounds is not None
            and _native_value_api().has_no_native_window(control)
        ):
            # No window of its own (a grid cell or column header, a title
            # bar): no second source can prove its value complete. A
            # read-only, non-password value read twice through UIA enters the
            # digest as its own kind, never masked, so OCR still reads its
            # pixels, and never counts as complete (UnverifiedValue).
            # Limit: a provider that truncates could hide a suffix that
            # changes while OCR also sees nothing change.
            # A RuntimeId binds the read to the element. A provider that
            # gives none (WinForms grid cells and headers) is bound by its
            # structural path instead; an unreadable RuntimeId refuses, and a
            # control with one never falls back to the path.
            own_runtime = _raw_runtime(control)
            if own_runtime is None:
                return _form_refused(
                    "observation",
                    "value_identity",
                    "value_identity_unavailable",
                    visited,
                )
            structural = len(own_runtime) == 0

            def windowless(c: object = control) -> Optional[str]:
                if structural:
                    return _form_windowless_path(c, window, hwnd, scope, auto)
                return _form_windowless_identity(c, window, hwnd, scope)

            bound_scope = windowless()
            unverified = _native_value_api().observe_uia_only_value(
                control,
                identity=windowless,
                structural=structural,
                allow_editable=_windowless_cell_in_scope(control, window, structural),
            )
            if unverified.value is None:
                reason = (
                    unverified.reason
                    if type(unverified.reason) is str
                    and unverified.reason in _FORM_REFUSAL_REASONS
                    else "value_unavailable"
                )
                return _form_refused("observation", "value", reason, visited)
            if bound_scope is None:
                return _form_refused(
                    "observation",
                    "value_identity",
                    "value_identity_unavailable",
                    visited,
                )
            if windowless() != bound_scope:
                return _form_refused(
                    "observation", "value_identity", "value_identity_changed", visited
                )
            assert bounds is not None
            fields.append(
                {
                    "kind": (
                        "uia_only_structural" if structural else "uia_only_unverified"
                    ),
                    "rect": _rect(bounds),
                    "text": unverified.value,
                    "state": state,
                    "value_proof": None,
                    "value_identity": None,
                }
            )
            if not children:
                continue
        elif on_screen and exposes and bounds is not None:
            # A real value capability owns a complete-value obligation on ANY
            # control type. Containers and generic value controls stay unmasked;
            # no Edit/Document or nominal label type may hide an unread value.
            value_identity = identity()
            observed = _form_field_value(control, identity)
            if not observed.complete:
                reason = (
                    observed.reason
                    if type(observed.reason) is str
                    and observed.reason in _FORM_REFUSAL_REASONS
                    else "value_unavailable"
                )
                return _form_refused("observation", "value", reason, visited)
            if observed.proof is None:
                return _form_refused(
                    "observation", "value", "value_proof_unavailable", visited
                )
            if value_identity is None:
                return _form_refused(
                    "observation",
                    "value_identity",
                    "value_identity_unavailable",
                    visited,
                )
            if identity() != value_identity:
                return _form_refused(
                    "observation", "value_identity", "value_identity_changed", visited
                )
            if (
                children
                or control_type
                not in _FORM_VALUE_TYPES | _FORM_NAMED_TYPES | _FORM_ITEM_TYPES
            ):
                kind = "value"
            else:
                kind = "edit" if control_type in _FORM_VALUE_TYPES else "text"
            fields.append(
                {
                    "kind": kind,
                    "rect": _rect(bounds),
                    "text": observed.value,
                    "state": state if kind == "text" else None,
                    "value_proof": observed.proof.payload(),
                    "value_identity": value_identity,
                }
            )
            if kind != "text":
                append_state()
            if not children:
                continue
        elif on_screen and (
            control_type in _FORM_VALUE_TYPES
            or (not children and control_type in _FORM_ITEM_TYPES)
        ):
            # A required field with no supported value source is unavailable;
            # pattern absence does not establish absence of business data.
            return _form_refused(
                "observation", "value", "required_value_unavailable", visited
            )
        elif control_type == "TitleBarControl":
            if bounds is not None and on_screen and title:
                fields.append(
                    {
                        "kind": "title_bar",
                        "rect": _rect(bounds),
                        "text": title,
                        "state": None,
                        "value_proof": None,
                        "value_identity": None,
                    }
                )
            append_state()
            continue
        elif not children and control_type in _FORM_NAMED_TYPES:
            if bounds is not None and on_screen:
                try:
                    guard(control)
                    name = " ".join(
                        str(_control_value(control, "Name", "") or "").split()
                    )
                    guard(control)
                    caption_probe = _form_boolean_observation(
                        control, _UIA_IS_VALUE_PATTERN_AVAILABLE
                    )
                    if caption_probe.value is not False:
                        return _form_refused(
                            "observation",
                            "caption",
                            "caption_capability_changed",
                            visited,
                            caption_probe.detail,
                        )
                except Exception:  # noqa: BLE001 - no sensitive/unknown fallback
                    return _form_refused(
                        "observation", "caption", "caption_unavailable", visited
                    )
                if name:
                    fields.append(
                        {
                            "kind": "text",
                            "rect": _rect(bounds),
                            "text": name,
                            "state": state,
                            "value_proof": None,
                            "value_identity": None,
                        }
                    )
                elif state is not None:
                    append_state()
            continue
        else:
            append_state()
        if children:
            if depth >= _MAX_UIA_DEPTH:
                return _form_refused("traversal", "limits", "depth_limit", visited)
            stack.extend((c, depth + 1) for c in reversed(children))
    if len(fields) > _MAX_FORM_FIELDS:
        return _form_refused("traversal", "limits", "field_limit", visited)
    return _FormProjectionObservation(fields)


def _window_form_fields_operation(
    payload: dict[str, Any], user32: Any, auto_loader: Callable[[], Any]
) -> dict[str, Any]:
    """One complete projection or its request-local non-content refusal."""
    data = _exact_object(
        payload,
        required=frozenset({"hwnd", "pid", "value_contract"}),
        label="window form fields",
    )
    _require_value_contract(data["value_contract"])
    frame_payload = {key: data[key] for key in ("hwnd", "pid")}
    framed = _window_operation("window-bounds", frame_payload, user32)
    window = framed.get("window")
    if window is None:
        return _form_unavailable(
            _FormProjectionRefusal("frame", "window", "window_unavailable")
        )
    hwnd, pid = window["hwnd"], window["pid"]
    known_window = (hwnd, pid)
    try:
        for candidate in user32.top_level_windows():
            if candidate == hwnd or user32.pid_of(candidate) != pid:
                continue
            if not user32.is_visible(candidate):
                continue
            cloaked = user32.is_cloaked(candidate)
            if cloaked is None or not cloaked:
                return _form_unavailable(
                    _FormProjectionRefusal(
                        "owned_windows", "window", "owned_window_present"
                    ),
                    known_window,
                )
    except Exception:  # noqa: BLE001 - no provider error text in diagnostics
        return _form_unavailable(
            _FormProjectionRefusal(
                "owned_windows", "window", "owned_window_inventory_unavailable"
            ),
            known_window,
        )

    def unchanged() -> bool:
        fresh = _window_operation("window-bounds", frame_payload, user32).get("window")
        if fresh != window:
            return False
        return all(
            candidate == hwnd
            or user32.pid_of(candidate) != pid
            or not user32.is_visible(candidate)
            or user32.is_cloaked(candidate) is True
            for candidate in user32.top_level_windows()
        )

    result: Optional[_FormProjectionObservation] = None
    try:
        auto = auto_loader()
        with auto.UIAutomationInitializerInThread():
            result = _window_form_fields(auto, hwnd, unchanged)
    except Exception:  # noqa: BLE001 - a cleanup error never overwrites first refusal
        if result is not None and result.refusal is not None:
            return _form_unavailable(result.refusal, known_window)
        return _form_unavailable(
            _FormProjectionRefusal("uia_setup", "uia", "uia_unavailable"), known_window
        )
    if result.refusal is not None:
        # No unchanged(), tree query or extra getter after the first refusal.
        return _form_unavailable(result.refusal, known_window)
    if result.fields is None:
        return _form_unavailable(
            _FormProjectionRefusal("uia_setup", "uia", "projection_unavailable"),
            known_window,
        )
    try:
        current = unchanged()
    except Exception:  # noqa: BLE001 - no extra source query to diagnose this
        current = False
    if not current:
        return _form_unavailable(
            _FormProjectionRefusal("final_scope", "window", "final_window_unavailable"),
            known_window,
        )
    return {"status": "ok", "window": window, "fields": result.fields, "refusal": None}


def _load_uiautomation() -> Any:
    try:
        import uiautomation as auto  # noqa: PLC0415 - Windows-only, lazy
    except Exception as exc:  # noqa: BLE001
        raise AgentRequestError(
            503, "uia_unavailable", "UI Automation is unavailable"
        ) from exc
    if os.name == "nt":
        import comtypes.client  # noqa: PLC0415

        comtypes.client.gen_dir = None
    return auto


def _perform_uia(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Perform one typed UIA operation on one COM-affine server thread."""
    if operation == "window-form-fields":
        if os.name != "nt":
            raise AgentRequestError(503, "uia_unavailable", "Win32 is unavailable")
        try:
            return _window_form_fields_operation(
                payload, _user32_factory(), _load_uiautomation
            )
        except AgentRequestError:
            raise
        except Exception:  # noqa: BLE001 - no provider exception text in receipt
            return _form_unavailable(
                _FormProjectionRefusal("uia_setup", "uia", "uia_unavailable")
            )
    if operation in _WINDOW_OPERATIONS:
        if os.name != "nt":
            raise AgentRequestError(503, "uia_unavailable", "Win32 is unavailable")
        try:
            return _window_operation(operation, payload, _user32_factory())
        except AgentRequestError:
            raise
        except Exception as exc:  # noqa: BLE001 - bounded, never a crash
            raise AgentRequestError(
                503, "uia_unavailable", "window state is unavailable"
            ) from exc
    try:
        import uiautomation as auto  # noqa: PLC0415 - Windows-only, lazy
    except Exception as exc:  # noqa: BLE001
        raise AgentRequestError(
            503, "uia_unavailable", "UI Automation is unavailable"
        ) from exc
    if os.name == "nt":
        # The guest interpreter is installed under Program Files. comtypes
        # otherwise tries to emit generated UIAutomationCore wrappers beside
        # the package and the interactive (non-admin) desktop user gets EACCES.
        # Official comtypes behavior supports gen_dir=None for in-memory-only
        # wrapper generation, preserving least privilege without preinstall
        # mutations or an elevation requirement.
        import comtypes.client  # noqa: PLC0415

        comtypes.client.gen_dir = None
    try:
        with auto.UIAutomationInitializerInThread():
            return _perform_uia_initialized(auto, operation, payload)
    except AgentRequestError:
        raise
    except Exception as exc:  # noqa: BLE001 - provider/COM failures are bounded
        raise AgentRequestError(
            503, "uia_unavailable", "UI Automation is unavailable"
        ) from exc


def is_loopback_host(host: str) -> bool:
    """True for ``localhost`` and loopback IP literals (``127.0.0.0/8``, ``::1``).

    Anything else, including ``0.0.0.0``, ``::`` and the empty string (which
    binds every interface), is treated as exposed.
    """
    import ipaddress

    value = (host or "").strip().strip("[]")
    if value.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


@dataclass
class AgentConfig:
    """Runtime configuration for the in-guest agent server.

    Args:
        host: Bind address. Defaults to loopback (``127.0.0.1``) -- the
            input endpoints are not exposed off-host unless this is set to
            ``0.0.0.0`` (or the guest IP) explicitly.
        port: TCP port (matches the WAA default the SSH tunnel expects).
        token: Bearer token. When set, every POST route and ``/screenshot``
            require ``Authorization: Bearer <token>``. It may be None only for
            a loopback bind; any other ``host`` without a token is refused.
        certfile: PEM certificate path. When set (with ``keyfile``) the listener
            serves **HTTPS** -- the PHI-bearing channel is encrypted in transit
            and the client pins this cert's fingerprint. Provisioned per run by
            the control plane (``win_agent.tls.generate_self_signed_cert``).
        keyfile: PEM private-key path matching ``certfile``. Required with it.
        allow_legacy_exec: Expose the legacy ``/execute_windows`` route, which
            accepts only allow-listed ``pyautogui`` input calls with literal
            arguments (never arbitrary Python). False by default; production
            uses only bounded typed operations. The field keeps its historical
            name for API compatibility.
    """

    host: str = "127.0.0.1"
    port: int = 5000
    token: Optional[str] = None
    certfile: Optional[str] = None
    keyfile: Optional[str] = None
    allow_legacy_exec: bool = False
    #: Test-only native overlays; requires authentication and defaults off.
    allow_qualification_faults: bool = False

    def authed(self) -> bool:
        """True when a bearer token is required."""
        return bool(self.token)

    def tls_enabled(self) -> bool:
        """True when the listener serves HTTPS (a cert/key pair is set)."""
        return bool(self.certfile and self.keyfile)

    def __post_init__(self) -> None:
        """Fail closed on an exposed bind without a token or a half TLS pair."""
        if not self.token and not is_loopback_host(self.host):
            raise ValueError(
                f"refusing to bind {self.host!r} without a token: the agent "
                "takes screenshots and drives input, so any non-loopback bind "
                "needs --token (or $OAFLOW_AGENT_TOKEN)"
            )
        if self.allow_qualification_faults and not self.token:
            raise ValueError("qualification faults require an authenticated agent")
        if bool(self.certfile) != bool(self.keyfile):
            raise ValueError(
                "TLS needs BOTH certfile and keyfile (got only one) -- refusing "
                "to fall back to plaintext HTTP for a PHI channel"
            )


def _grab_desktop_png() -> bytes:
    """Capture the full virtual desktop as PNG bytes (mss + Pillow).

    Imported lazily and only on the screenshot path so the module loads on any
    OS. ``monitors[0]`` is the union of all monitors, so multi-monitor / DPI
    layouts are captured whole with absolute coordinates.
    """
    import mss  # noqa: PLC0415 - Windows-only, imported lazily by design
    from PIL import Image  # noqa: PLC0415

    with mss.mss() as sct:
        mon = sct.monitors[0]
        raw = sct.grab(mon)
        img = Image.frombytes("RGB", raw.size, raw.rgb)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _active_console_session() -> int:
    """Which console session this process is attached to (-1 if unknown)."""
    try:
        import ctypes  # noqa: PLC0415

        # ``ctypes.windll`` exists only on Windows; access it dynamically so
        # this stays importable + type-checkable on macOS/Linux CI.
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return -1
        return int(windll.kernel32.WTSGetActiveConsoleSessionId())
    except Exception:  # noqa: BLE001 - non-Windows / probe failure
        return -1


def _session_is_active(session_id: int) -> bool:
    """True when this Windows session has a live display and input.

    That is the console session, or a remote (RDP, Citrix) session that is
    connected. A disconnected session draws nothing and takes no input.
    """

    if session_id == _active_console_session():
        return True
    try:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:
            return False
        wtsapi32 = win_dll("wtsapi32", use_last_error=True)
        wtsapi32.WTSQuerySessionInformationW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.DWORD),
        ]
        wtsapi32.WTSQuerySessionInformationW.restype = wintypes.BOOL
        wtsapi32.WTSFreeMemory.argtypes = [ctypes.c_void_p]
        wtsapi32.WTSFreeMemory.restype = None
        buffer = ctypes.c_void_p()
        size = wintypes.DWORD()
        # WTSConnectState (8) of this server's (0) session.
        if not wtsapi32.WTSQuerySessionInformationW(
            None, session_id, 8, ctypes.byref(buffer), ctypes.byref(size)
        ):
            return False
        try:
            if size.value < ctypes.sizeof(ctypes.c_int) or not buffer.value:
                return False
            state = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_int)).contents.value
        finally:
            wtsapi32.WTSFreeMemory(buffer)
        return int(state) == 0  # WTSActive
    except Exception:  # noqa: BLE001 - unavailable means not active
        return False


def _bounded_application_identifier(name: str) -> Optional[str]:
    """Canonicalize one executable basename into the public context-id syntax."""

    stem = os.path.splitext(os.path.basename(name))[0]
    ascii_name = (
        unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode("ascii")
    )
    identifier = "".join(
        char.casefold()
        if char.isascii() and (char.isalnum() or char in "._:/-")
        else "-"
        for char in ascii_name
    )
    identifier = "-".join(part for part in identifier.split("-") if part)
    identifier = identifier.strip("-._:/")[:128]
    if not identifier or not identifier[0].isalnum():
        return None
    return identifier


def _process_image_path(pid: int) -> Optional[str]:
    """Full executable path of one live process, or None."""

    if os.name != "nt" or not isinstance(pid, int) or pid <= 0:
        return None
    try:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:
            return None
        kernel32 = win_dll("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        process = kernel32.OpenProcess(0x1000, False, pid)
        if not process:
            return None
        try:
            size = wintypes.DWORD(32768)
            path = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(
                process, 0, path, ctypes.byref(size)
            ):
                return None
            return path.value or None
        finally:
            kernel32.CloseHandle(process)
    except Exception:  # noqa: BLE001 - unavailable means unverifiable
        return None


def _process_image_identifier(pid: int) -> Optional[str]:
    """Canonical executable basename of one live process, or None."""

    path = _process_image_path(pid)
    return _bounded_application_identifier(path) if path else None


#: File-size bound for an image digest. Each request re-reads current bytes;
#: metadata can reject concurrent changes but never authorizes cached identity.
_IMAGE_DIGEST_MAX_BYTES = 2 * 1024 * 1024 * 1024


def _file_key(path: str) -> tuple[str, int, int, int, int]:
    stat = os.stat(path)
    return (
        os.path.normcase(path),
        int(stat.st_size),
        int(stat.st_mtime_ns),
        int(stat.st_ctime_ns),
        int(stat.st_ino),
    )


def _image_file_digest(path: str) -> Optional[str]:
    """``sha256:<hex>`` of one executable file's bytes, or None."""

    try:
        key = _file_key(path)
        if key[1] > _IMAGE_DIGEST_MAX_BYTES:
            return None
        digest = hashlib.sha256()
        with open(path, "rb") as image:
            for chunk in iter(lambda: image.read(1024 * 1024), b""):
                digest.update(chunk)
        if _file_key(path) != key:
            return None
        return f"sha256:{digest.hexdigest()}"
    except Exception:  # noqa: BLE001 - unavailable means unverifiable
        return None


def _process_start_ns(pid: int) -> Optional[int]:
    """When one live process started, in Unix nanoseconds, or None."""

    if os.name != "nt" or pid <= 0:
        return None
    try:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:
            return None
        kernel32 = win_dll("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [
            ctypes.POINTER(wintypes.FILETIME)
        ] * 4
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        process = kernel32.OpenProcess(0x1000, False, pid)
        if not process:
            return None
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            if not kernel32.GetProcessTimes(process, *(ctypes.byref(t) for t in times)):
                return None
        finally:
            kernel32.CloseHandle(process)
        created = (int(times[0].dwHighDateTime) << 32) | int(times[0].dwLowDateTime)
        # FILETIME counts 100 ns ticks from 1601-01-01.
        return (created - 116444736000000000) * 100
    except Exception:  # noqa: BLE001 - unavailable means unverifiable
        return None


def _running_image_digest(pid: int, path: str) -> Optional[str]:
    """The digest of ``path`` only if it is still the file the process loaded.

    An updater that replaces an executable while it runs leaves the old code
    in memory and a new file on disk. A file changed after the process
    started is therefore not evidence for the running code, and yields None.
    """

    started = _process_start_ns(pid)
    if started is None:
        return None
    try:
        key = _file_key(path)
    except OSError:
        return None
    if max(key[2], key[3]) > started:
        return None
    return _image_file_digest(path)


def _foreground_window_identity() -> Optional[tuple[int, int]]:
    """Foreground window and owning process, without reading a window title."""

    if os.name != "nt":
        return None
    try:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:
            return None
        user32 = win_dll("user32", use_last_error=True)
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wintypes.DWORD()
        if (
            not user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            or not pid.value
        ):
            return None
    except Exception:  # noqa: BLE001 - unavailable means unverifiable
        return None
    return int(hwnd), int(pid.value)


def _foreground_process_id() -> Optional[int]:
    """The process that owns the foreground window, without reading its title."""
    identity = _foreground_window_identity()
    return identity[1] if identity is not None else None


def _foreground_application_identity() -> Optional[str]:
    """Observe the foreground executable without reading its window title."""

    pid = _foreground_process_id()
    return _process_image_identifier(pid) if pid is not None else None


def _foreground_application_image() -> tuple[Optional[str], Optional[str]]:
    """The foreground executable's basename identity and its file digest.

    Both come from the same process image path, so the version can never
    describe a different program than the identity. The digest covers that
    executable file only: for an app run by a shared host (a script
    interpreter, a browser, a runtime that loads the app's own libraries) it
    pins the host, not the app's code.
    """

    pid = _foreground_process_id()
    path = _process_image_path(pid) if pid is not None else None
    if path is None:
        return None, None
    identity = _bounded_application_identifier(path)
    if identity is None:
        return None, None
    assert pid is not None
    return identity, _running_image_digest(pid, path)


def _native_session_digest() -> Optional[str]:
    """Hash the live machine + interactive Windows logon-session identity."""

    if os.name != "nt":
        return None
    try:
        import ctypes  # noqa: PLC0415
        import importlib  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        class Luid(ctypes.Structure):
            _fields_ = [
                ("LowPart", wintypes.DWORD),
                ("HighPart", wintypes.LONG),
            ]

        class TokenStatistics(ctypes.Structure):
            _fields_ = [
                ("TokenId", Luid),
                ("AuthenticationId", Luid),
                ("ExpirationTime", ctypes.c_longlong),
                ("TokenType", wintypes.DWORD),
                ("ImpersonationLevel", wintypes.DWORD),
                ("DynamicCharged", wintypes.DWORD),
                ("DynamicAvailable", wintypes.DWORD),
                ("GroupCount", wintypes.DWORD),
                ("PrivilegeCount", wintypes.DWORD),
                ("ModifiedId", Luid),
            ]

        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:
            return None
        kernel32 = win_dll("kernel32", use_last_error=True)
        advapi32 = win_dll("advapi32", use_last_error=True)
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.ProcessIdToSessionId.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.ProcessIdToSessionId.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        advapi32.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi32.GetTokenInformation.restype = wintypes.BOOL
        session_id = wintypes.DWORD()
        if not kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session_id)):
            return None
        if not _session_is_active(int(session_id.value)):
            return None

        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(
            kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)
        ):
            return None
        try:
            stats = TokenStatistics()
            returned = wintypes.DWORD()
            if not advapi32.GetTokenInformation(
                token,
                10,  # TokenStatistics
                ctypes.byref(stats),
                ctypes.sizeof(stats),
                ctypes.byref(returned),
            ):
                return None
        finally:
            kernel32.CloseHandle(token)

        winreg = importlib.import_module("winreg")
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
        ) as key:
            machine_guid = str(winreg.QueryValueEx(key, "MachineGuid")[0])
        authentication_id = (
            f"{int(stats.AuthenticationId.HighPart)}:"
            f"{int(stats.AuthenticationId.LowPart)}"
        )
        material = (
            f"windows-session-v1\0{machine_guid}\0{int(session_id.value)}"
            f"\0{authentication_id}"
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()
    except Exception:  # noqa: BLE001 - unavailable means unverifiable
        return None


def _environment_digest() -> Optional[str]:
    """Hash this Windows installation: machine id and exact OS build.

    PHI-free and stable across sign-ins, so a qualification bound to one
    machine and OS build is refused on another or after an OS update.
    """

    if os.name != "nt":
        return None
    try:
        import importlib  # noqa: PLC0415

        winreg = importlib.import_module("winreg")
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
        ) as key:
            machine_guid = str(winreg.QueryValueEx(key, "MachineGuid")[0])
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",
        ) as key:
            build = str(winreg.QueryValueEx(key, "CurrentBuildNumber")[0])
            try:
                revision = str(int(winreg.QueryValueEx(key, "UBR")[0]))
            except OSError:
                revision = ""
        if not machine_guid or not build:
            return None
        material = f"windows-environment-v1\0{machine_guid}\0{build}\0{revision}"
        return hashlib.sha256(material.encode("utf-8")).hexdigest()
    except Exception:  # noqa: BLE001 - unavailable means unverifiable
        return None


def _execution_context_identity() -> dict[str, Any]:
    """Return PHI-free identities observed from live Windows OS state.

    ``application`` and ``application_version`` describe the same foreground
    executable (its basename and the SHA-256 of its file); ``environment``
    hashes the machine id and OS build. All four come from this one call so
    a qualification observer sees one consistent snapshot.
    """

    application, application_version = _foreground_application_image()
    return {
        "status": "ok",
        "application": application,
        "application_version": application_version,
        "session": _native_session_digest(),
        "environment": _environment_digest(),
        "workflow_state": None,
    }


def make_handler_class(
    config: AgentConfig,
    grab_fn: GrabFn = _grab_desktop_png,
    input_fn: InputFn = _perform_input,
    uia_fn: UiaFn = _perform_uia,
    context_fn: ContextFn = _execution_context_identity,
    legacy_fn: LegacyFn = _perform_legacy_calls,
    fault_controller: Any = None,
) -> type[BaseHTTPRequestHandler]:
    """Build the request-handler class bound to ``config`` and ``grab_fn``.

    ``grab_fn`` is injectable so tests drive the real HTTP roundtrip with a
    deterministic fake frame (no mss / no live desktop).
    """

    faults = None
    fault_error: tuple[type[Exception], ...] = ()
    if config.allow_qualification_faults:
        try:
            from openadapt_flow.backends.win_agent.qualification_faults import (
                FaultStagingError,
                QualificationFaultController,
                validate_identity_offset,
            )
        except ModuleNotFoundError:
            # launch_agent deploys this script and its helper side by side.
            from win_agent_qualification_faults import (  # type: ignore[no-redef,import-not-found]
                FaultStagingError,
                QualificationFaultController,
                validate_identity_offset,
            )
        fault_error = (FaultStagingError,)
        faults = fault_controller or QualificationFaultController(uia_fn, grab_fn)

    keyboards = None
    keyboard_errors: tuple[type[Exception], ...] = ()
    keyboard_refusals: tuple[type[Exception], ...] = ()
    keyboard_uncertain: tuple[type[Exception], ...] = ()
    if config.authed():
        try:
            from openadapt_flow.backends.win_agent.keyboard_lease import (
                KeyboardDeliveryUncertain,
                KeyboardLeaseController,
                KeyboardLeaseError,
                KeyboardLeaseRefused,
            )
        except ModuleNotFoundError:
            from win_agent_keyboard_lease import (  # type: ignore[no-redef,import-not-found]
                KeyboardDeliveryUncertain,
                KeyboardLeaseController,
                KeyboardLeaseError,
                KeyboardLeaseRefused,
            )
        keyboard_uncertain = (KeyboardDeliveryUncertain,)
        keyboard_errors, keyboard_refusals = (
            (KeyboardLeaseError,),
            (KeyboardLeaseRefused,),
        )

        def deliver_keyboard(data: dict[str, Any]) -> dict[str, Any]:
            assert keyboards is not None
            if input_fn is _perform_input:
                return _perform_input(
                    data,
                    keyboard_guard=keyboards.require_current_target,
                    clipboard_prepared=True,
                )
            return input_fn(data)

        keyboards = KeyboardLeaseController(
            uia_fn,
            grab_fn,
            context_fn,
            deliver_keyboard,
            prepare=_prepare_keyboard_input if input_fn is _perform_input else None,
            current_focus=lambda: uia_fn("focused-runtime-target", {}),
        )

    class AgentHandler(BaseHTTPRequestHandler):
        qualification_fault_controller = faults
        server_version = "OAFlowWinAgent/1.0"

        def log_message(self, *args: object) -> None:  # noqa: D401 - silence
            """Suppress the default stderr access log (noisy in-guest)."""

        # -- helpers ---------------------------------------------------------

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_json(self, status: int, payload: dict) -> None:
            self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

        def _authorized(self) -> bool:
            """Constant-time bearer-token check (True when auth disabled)."""
            if not config.authed():
                return True
            header = self.headers.get("Authorization", "")
            prefix = "Bearer "
            if not header.startswith(prefix):
                return False
            presented = header[len(prefix) :].strip()
            return hmac.compare_digest(presented, config.token or "")

        def _reject_unauthorized(self) -> None:
            self._send_json(401, {"status": "error", "error": "unauthorized"})

        # -- routes ----------------------------------------------------------

        def do_GET(self) -> None:  # noqa: N802 - stdlib naming
            if self.path == "/health":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "agent": "openadapt_flow.win_agent",
                        "active_console_session": _active_console_session(),
                        "auth_required": config.authed(),
                        "capabilities": [
                            "screenshot",
                            "context_identity_v1",
                            "context_environment_v1",
                            "typed_input_v1",
                            *(
                                ["native_keyboard_lease_v1", "native_editable_value_v2"]
                                if keyboards is not None
                                else []
                            ),
                            "guarded_input_v1",
                            "uia_v1",
                            "uia_read_v1",
                            "window_bounds_v1",
                            "window_form_fields_v1",
                            "uia_authoring_tree_v1",
                            "native_focus_v1",
                            *(
                                ["qualification_faults_v1"]
                                if faults is not None
                                else []
                            ),
                            *(
                                ["legacy_waa_input_v1"]
                                if config.allow_legacy_exec
                                else []
                            ),
                        ],
                    },
                )
                return
            if self.path == "/screenshot":
                if not self._authorized():
                    self._reject_unauthorized()
                    return
                try:
                    png = grab_fn()
                except Exception as e:  # noqa: BLE001 - report, never crash loop
                    # The traceback stays in the guest's own log; the HTTP
                    # client gets only the bounded error message.
                    traceback.print_exc(file=sys.stderr)
                    self._send_json(500, {"status": "error", "error": str(e)})
                    return
                if not png.startswith(_PNG_SIGNATURE):
                    self._send_json(
                        500, {"status": "error", "error": "grabber did not return PNG"}
                    )
                    return
                self._send(200, png, "image/png")
                return
            self._send_json(404, {"status": "error", "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802 - stdlib naming
            typed_routes = {
                "/input": ("input", ""),
                "/input/guarded": ("guarded-input", ""),
                "/context/identity": ("context", "identity"),
                "/uia/locator-at": ("uia", "locator-at"),
                "/uia/element-identity-at": ("uia", "element-identity-at"),
                "/uia/authoring-tree": ("uia", "authoring-tree"),
                "/window/root-at": ("uia", "window-root-at"),
                "/window/owned-over": ("uia", "owned-window-over"),
                "/window/bounds": ("uia", "window-bounds"),
                "/window/form-fields": ("uia", "window-form-fields"),
                "/uia/text-at-point": ("uia", "text-at-point"),
                "/uia/focused-field-label": ("uia", "focused-field-label"),
                "/uia/editable-value": ("uia", "editable-value"),
                "/uia/focused-target": ("uia", "focused-target"),
                "/uia/identity-candidates-at": ("uia", "identity-candidates-at"),
                "/uia/find": ("uia", "find"),
                "/uia/act": ("uia", "act"),
                "/uia/read": ("uia", "read"),
                "/uia/tree": ("uia", "tree"),
            }
            if faults is not None:
                typed_routes.update(
                    {
                        "/qualification/fault": ("qualification", "stage"),
                        "/qualification/clear": ("qualification", "clear"),
                    }
                )
            if keyboards is not None:
                typed_routes.update(
                    {
                        "/keyboard/lease": ("keyboard-lease", "observe"),
                        "/keyboard/input": ("keyboard-lease", "deliver"),
                    }
                )
            is_legacy = self.path == "/execute_windows" and config.allow_legacy_exec
            if self.path not in typed_routes and not is_legacy:
                self._send_json(404, {"status": "error", "error": "not found"})
                return
            if not self._authorized():
                self._reject_unauthorized()
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._send_json(
                    400,
                    {
                        "status": "error",
                        "code": "invalid_content_length",
                        "error": "Content-Length must be an integer",
                    },
                )
                return
            if length < 0:
                self._send_json(
                    400,
                    {
                        "status": "error",
                        "code": "invalid_content_length",
                        "error": "Content-Length must be non-negative",
                    },
                )
                return
            if length > _MAX_BODY_BYTES:
                self._send_json(
                    413,
                    {
                        "status": "error",
                        "code": "body_too_large",
                        "error": "request body exceeds the bounded contract",
                    },
                )
                return
            raw = self.rfile.read(length) if length else b""
            try:
                data = json.loads(raw or b"{}")
            except Exception:  # noqa: BLE001
                self._send_json(400, {"status": "error", "error": "invalid JSON body"})
                return
            if not isinstance(data, dict):
                self._send_json(
                    400,
                    {
                        "status": "error",
                        "code": "invalid_schema",
                        "error": "body must be an object",
                    },
                )
                return
            if self.path in typed_routes:
                kind, operation = typed_routes[self.path]
                try:
                    if kind == "qualification":
                        assert faults is not None
                        if operation == "clear":
                            data = _exact_object(
                                data,
                                required=frozenset({"mutation_id"}),
                                label="qualification cleanup",
                            )
                            token = data["mutation_id"]
                            if (
                                not isinstance(token, str)
                                or len(token) != 32
                                or any(c not in "0123456789abcdef" for c in token)
                            ):
                                raise AgentRequestError(
                                    400, "invalid_schema", "invalid mutation id"
                                )
                            result = faults.clear(token)
                        else:
                            data = _exact_object(
                                data,
                                required=frozenset({"kind", "locator"}),
                                optional=frozenset({"identity_offset"}),
                                label="qualification fault",
                            )
                            kind_value = data["kind"]
                            # "occlusion" is a native test overlay, not a
                            # campaign fault (see qualification_faults).
                            if not isinstance(kind_value, str) or kind_value not in {
                                "ambiguity",
                                "wrong_identity",
                                "stale_identity",
                                "occlusion",
                            }:
                                raise AgentRequestError(
                                    400, "invalid_schema", "unknown qualification fault"
                                )
                            try:
                                offset = validate_identity_offset(
                                    data.get("identity_offset"), kind_value
                                )
                            except ValueError as exc:
                                raise AgentRequestError(
                                    400, "invalid_schema", str(exc)
                                ) from exc
                            locator = _locator_payload(data["locator"])
                            result = (
                                faults.stage(
                                    kind_value, locator, identity_offset=offset
                                )
                                if offset is not None
                                else faults.stage(kind_value, locator)
                            )
                        self._send_json(200, result)
                        return
                    if kind == "keyboard-lease":
                        assert keyboards is not None
                        if operation == "observe":
                            _exact_object(data, label="keyboard lease observation")
                            result = keyboards.issue()
                        else:
                            request = _exact_object(
                                data,
                                required=frozenset(
                                    {"lease_id", "expected_frame_sha256", "input"}
                                ),
                                label="keyboard lease input",
                            )
                            result = keyboards.deliver(
                                request["lease_id"],
                                request["expected_frame_sha256"],
                                request["input"],
                            )
                        self._send_json(200, result)
                        return
                    if kind == "context":
                        _exact_object(data, label="context identity request")
                    if kind == "guarded-input":
                        guarded = _exact_object(
                            data,
                            required=frozenset(
                                {
                                    "expected_frame_sha256",
                                    "expected_context",
                                    "input",
                                }
                            ),
                            optional=frozenset({"focus_point"}),
                            label="guarded input request",
                        )
                        expected_frame = guarded["expected_frame_sha256"]
                        if (
                            not isinstance(expected_frame, str)
                            or len(expected_frame) != 64
                            or any(
                                char not in "0123456789abcdef"
                                for char in expected_frame
                            )
                        ):
                            raise AgentRequestError(
                                400,
                                "invalid_schema",
                                "expected_frame_sha256 must be lowercase SHA-256",
                            )
                        expected_context = _exact_object(
                            guarded["expected_context"],
                            required=frozenset(
                                {"application", "session", "workflow_state"}
                            ),
                            # context_environment_v1: the executable's digest
                            # and the environment, compared like the others.
                            optional=frozenset({"application_version", "environment"}),
                            label="expected_context",
                        )
                        for key, value in expected_context.items():
                            if value is not None and (
                                not isinstance(value, str) or not 1 <= len(value) <= 128
                            ):
                                raise AgentRequestError(
                                    400,
                                    "invalid_schema",
                                    f"expected_context.{key} is invalid",
                                )
                        input_payload = _exact_object(
                            guarded["input"],
                            optional=frozenset(
                                {
                                    "action",
                                    "x",
                                    "y",
                                    "double",
                                    "button",
                                    "end_x",
                                    "end_y",
                                    "text",
                                    "interval_s",
                                    "keys",
                                    "horizontal_notches",
                                    "vertical_notches",
                                }
                            ),
                            label="guarded input payload",
                        )
                        current_png = grab_fn()
                        if not current_png.startswith(_PNG_SIGNATURE):
                            raise AgentRequestError(
                                503,
                                "capture_unavailable",
                                "guarded frame capture is unavailable",
                            )
                        if not hmac.compare_digest(
                            hashlib.sha256(current_png).hexdigest(),
                            expected_frame,
                        ):
                            raise AgentRequestError(
                                409,
                                "stale_frame",
                                "desktop frame changed after identity verification",
                            )
                        current_context = context_fn()
                        for key, expected in expected_context.items():
                            if current_context.get(key) != expected:
                                raise AgentRequestError(
                                    409,
                                    "stale_context",
                                    "execution context changed after identity "
                                    "verification",
                                )
                        focus_point = guarded.get("focus_point")
                        action = input_payload.get("action")
                        if action in {"type_text", "press"}:
                            focus = _exact_object(
                                focus_point,
                                required=frozenset({"x", "y"}),
                                label="focus_point",
                            )
                            focus_result = uia_fn(
                                "focused-at-point",
                                {
                                    "x": _bounded_int(focus["x"], "focus_point.x"),
                                    "y": _bounded_int(focus["y"], "focus_point.y"),
                                },
                            )
                            if focus_result.get("focused") is not True:
                                raise AgentRequestError(
                                    409,
                                    "stale_focus",
                                    "focused UIA target changed after identity "
                                    "verification",
                                )
                        elif focus_point is not None:
                            raise AgentRequestError(
                                400,
                                "invalid_schema",
                                "focus_point is only valid for keyboard input",
                            )
                        result = input_fn(input_payload)
                    else:
                        result = (
                            input_fn(data)
                            if kind == "input"
                            else context_fn()
                            if kind == "context"
                            else uia_fn(operation, data)
                        )
                except fault_error as exc:
                    self._send_json(
                        409,
                        {
                            "status": "error",
                            "code": str(exc),
                            "error": "qualification mutation was refused",
                        },
                    )
                    return
                except keyboard_uncertain as exc:
                    self._send_json(500, exc.payload())  # type: ignore[attr-defined]
                    return
                except keyboard_refusals as exc:
                    self._send_json(409, exc.payload())  # type: ignore[attr-defined]
                    return
                except keyboard_errors:
                    self._send_json(
                        409,
                        {
                            "status": "error",
                            "code": "keyboard_lease_unavailable",
                            "error": "native keyboard lease refused",
                        },
                    )
                    return
                except AgentRequestError as exc:
                    self._send_json(
                        exc.status,
                        {"status": "error", "code": exc.code, "error": str(exc)},
                    )
                    return
                except Exception as exc:  # noqa: BLE001 - bounded generic error, no traceback/PHI
                    if kind == "keyboard-lease":
                        allowed = (
                            RuntimeError,
                            OSError,
                            TypeError,
                            ValueError,
                            KeyError,
                        )
                        self._send_json(
                            500,
                            {
                                "status": "error",
                                "code": "keyboard_delivery_uncertain",
                                "reason": "unclassified_native_failure",
                                "failure_type": type(exc).__name__
                                if type(exc) in allowed
                                else "Exception",
                            },
                        )
                        return
                    self._send_json(
                        500,
                        {
                            "status": "error",
                            "code": "operation_failed",
                            "error": "typed agent operation failed",
                        },
                    )
                    return
                self._send_json(200, result)
                return
            command = data.get("command")
            if not isinstance(command, str):
                self._send_json(
                    400, {"status": "error", "error": "command must be a string"}
                )
                return
            self._run_legacy_command(command)

        def _run_legacy_command(self, command: str) -> None:
            """Run a legacy WAA command through the closed interpreter.

            The command is parsed by :func:`parse_legacy_command` and only the
            resulting allow-listed pyautogui input calls are dispatched; client
            text is never compiled or executed. A refused command is HTTP 400
            (or 413) with a stable ``code``; a failing input call is HTTP 500
            with a bounded message and no traceback, so a wrong-write still
            surfaces as an ERROR rather than a silent no-op.
            """
            try:
                calls = parse_legacy_command(command)
                result = legacy_fn(calls)
            except AgentRequestError as exc:
                self._send_json(
                    exc.status,
                    {"status": "error", "code": exc.code, "error": str(exc)},
                )
                return
            except Exception:  # noqa: BLE001 - bounded error, no traceback/PHI
                self._send_json(
                    500,
                    {
                        "status": "error",
                        "code": "operation_failed",
                        "error": "legacy input operation failed",
                    },
                )
                return
            self._send_json(200, result)

    return AgentHandler


def create_server(
    config: Optional[AgentConfig] = None,
    *,
    grab_fn: GrabFn = _grab_desktop_png,
    input_fn: InputFn = _perform_input,
    uia_fn: UiaFn = _perform_uia,
    context_fn: ContextFn = _execution_context_identity,
    legacy_fn: LegacyFn = _perform_legacy_calls,
    fault_controller: Any = None,
) -> HTTPServer:
    """Build (but do not start) the COM-affine agent HTTP server.

    Args:
        config: Bind/auth configuration (defaults to loopback, no token).
        grab_fn: Desktop-capture callable returning PNG bytes (injectable for
            tests).

    Returns:
        An ``HTTPServer`` bound to ``config.host:config.port``. When ``config``
        carries a cert/key pair the listening socket is wrapped in TLS (the
        server speaks HTTPS). Requests are serialized on the serve thread
        because UIA controls are COM-apartment-bound.
    """
    config = config or AgentConfig()
    handler = make_handler_class(
        config, grab_fn, input_fn, uia_fn, context_fn, legacy_fn, fault_controller
    )

    # UIAutomation controls and patterns are apartment/thread-affine. A
    # single-threaded HTTPServer keeps every request on the serve_forever
    # thread; _perform_uia initializes that thread's COM apartment per request.
    class AgentServer(HTTPServer):
        def server_close(self) -> None:
            try:
                faults = getattr(handler, "qualification_fault_controller", None)
                if faults is not None:
                    faults.close()
            finally:
                super().server_close()

    server = AgentServer((config.host, config.port), handler)
    if config.tls_enabled():
        # Normal runs deploy this script without the package. Qualification
        # explicitly deploys its bounded helper beside it.
        # The control plane mints the cert; the guest needs stdlib ssl only.
        import ssl  # noqa: PLC0415

        assert config.certfile is not None and config.keyfile is not None
        for path in (config.certfile, config.keyfile):
            if not os.path.exists(path):
                raise FileNotFoundError(f"TLS material not found: {path}")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(config.certfile, config.keyfile)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    return server


def main(argv: Optional[list[str]] = None) -> None:
    """CLI entry point: run the agent server until interrupted."""
    parser = argparse.ArgumentParser(
        description="OpenAdapt-flow in-guest Windows agent",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="bind address (default loopback; use 0.0.0.0 to expose to the host)",
    )
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument(
        "--token",
        default=os.environ.get(TOKEN_ENV_VAR),
        help=(
            "optional bearer token required on /screenshot and "
            f"/execute_windows (falls back to ${TOKEN_ENV_VAR})"
        ),
    )
    parser.add_argument(
        "--certfile",
        default=os.environ.get(CERTFILE_ENV_VAR),
        help=(
            "PEM certificate; with --keyfile serves HTTPS (encrypt PHI in "
            f"transit). Falls back to ${CERTFILE_ENV_VAR}."
        ),
    )
    parser.add_argument(
        "--keyfile",
        default=os.environ.get(KEYFILE_ENV_VAR),
        help=f"PEM private key matching --certfile (falls back to ${KEYFILE_ENV_VAR})",
    )
    parser.add_argument(
        "--allow-legacy-commands",
        "--allow-legacy-exec",
        dest="allow_legacy_exec",
        action="store_true",
        help=(
            "DEVELOPMENT ONLY: expose /execute_windows for allow-listed pyautogui "
            "input calls (arbitrary Python is always refused). "
            "--allow-legacy-exec is the deprecated spelling."
        ),
    )
    parser.add_argument(
        "--allow-qualification-faults",
        action="store_true",
        help="TEST ONLY: authenticated, bounded native qualification overlays",
    )
    args = parser.parse_args(argv)
    try:
        config = AgentConfig(
            host=args.host,
            port=args.port,
            token=args.token,
            certfile=args.certfile,
            keyfile=args.keyfile,
            allow_legacy_exec=args.allow_legacy_exec,
            allow_qualification_faults=args.allow_qualification_faults,
        )
    except ValueError as exc:
        parser.error(str(exc))
    server = create_server(config)
    scheme = "https" if config.tls_enabled() else "http"
    print(
        f"[win-agent] listening on {scheme}://{config.host}:{config.port} "
        f"(tls={'on' if config.tls_enabled() else 'OFF'}, "
        f"auth={'on' if config.authed() else 'OFF'}, "
        f"legacy_commands={'on' if config.allow_legacy_exec else 'OFF'}, "
        f"session={_active_console_session()})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover - interactive
        pass
    finally:
        server.server_close()


if __name__ == "__main__":  # pragma: no cover
    main()
