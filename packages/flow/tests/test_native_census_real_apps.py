"""Row census against real native list apps (opt-in, one per platform).

Each test starts a small native app showing a worklist, reads it through the
backend's real accessibility code, and checks the census: identical rows are
ambiguous, distinct record ids pick the recorded row, a unique row runs.

* Windows: a WPF ``ListBox`` whose items carry ``AutomationProperties
  .AutomationId``, read through the guest agent's UI Automation census.
  Set ``OPENADAPT_TEST_WINDOWS_UIA=1``; needs the ``uiautomation`` package.
* macOS: a view-based ``NSTableView`` (tests/native_apps/Worklist.swift, built
  with ``swiftc``) whose cells carry an identifier, read through
  ``QuartzMacAXClient.row_census``. Set ``OPENADAPT_TEST_MACOS_AX=1``; needs
  PyObjC and Accessibility access for the test process.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Optional

import pytest

from openadapt_flow.runtime import identity_template as itmpl
from openadapt_flow.runtime.identity_census import CensusDecision, decide
from tests._native_app_startup import (
    NativeAppStartupError,
    stop_owned_process,
    wait_for_rendered_items,
)

pytestmark = pytest.mark.timeout(180)

TITLE = "OA Census Worklist"
SAME = "John Smith Follow-up Dr Lee"
OTHER = "Maria Garcia Intake Dr Lee"


def _decide(census: Optional[dict], recorded_key: Optional[str] = None):
    tmpl = itmpl.build_identity_template(
        None, structured_identity="x", record_key=recorded_key
    )
    assert tmpl is not None
    return decide(
        census,
        has_recorded_key=tmpl.record_key is not None,
        key_matches=lambda key: itmpl.record_key_matches(tmpl, key),
    )


def _wait(predicate, timeout_s: float = 30.0) -> Any:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.5)
    raise AssertionError("the native test app did not appear")


# -- Windows (WPF + UI Automation) ---------------------------------------------

_WPF_APP = r"""
param([string]$RowsJson, [string]$ReadyPath)
$ErrorActionPreference = 'Stop'
try {
    Add-Type -AssemblyName PresentationFramework
    $rows = $RowsJson | ConvertFrom-Json
    $window = New-Object System.Windows.Window
    $window.Title = '__TITLE__'
    $window.Width = 520
    $window.Height = 360
    $window.Left = 40
    $window.Top = 40
    # Hosted runners keep other windows open; stay above them so the test
    # points hit this window's rows.
    $window.WindowStartupLocation = 'Manual'
    $window.WindowState = 'Normal'
    $window.Topmost = $true
    $window.ShowActivated = $true
    $list = New-Object System.Windows.Controls.ListBox
    foreach ($row in $rows) {
        $item = New-Object System.Windows.Controls.ListBoxItem
        $panel = New-Object System.Windows.Controls.StackPanel
        $panel.Orientation = 'Horizontal'
        foreach ($cell in $row.cells) {
            $text = New-Object System.Windows.Controls.TextBlock
            $text.Text = $cell
            $text.Margin = '0,0,24,0'
            [void]$panel.Children.Add($text)
        }
        $item.Content = $panel
        if ($row.id) {
            [System.Windows.Automation.AutomationProperties]::SetAutomationId($item, $row.id)
        }
        [void]$list.Items.Add($item)
    }
    $window.Content = $list
    $window.add_Loaded({ [void]$window.Activate() })
    $window.add_ContentRendered({
        if ([System.IO.File]::Exists($ReadyPath)) { return }
        $window.WindowState = 'Normal'
        $window.Topmost = $true
        [void]$window.Activate()
        $helper = [System.Windows.Interop.WindowInteropHelper]::new($window)
        $signal = @{
            event = 'content_rendered'
            pid = $PID
            hwnd = $helper.Handle.ToInt64()
            rows = $list.Items.Count
        }
        $temporary = $ReadyPath + '.tmp'
        [System.IO.File]::WriteAllText($temporary, ($signal | ConvertTo-Json -Compress))
        [System.IO.File]::Move($temporary, $ReadyPath)
    })
    [void]$window.ShowDialog()
} catch {
    [Console]::Error.WriteLine($_.Exception.ToString())
    exit 1
}
""".replace("__TITLE__", TITLE)


def _raise_windows_hwnd(hwnd: int, user32: Any = None) -> None:
    """Restore the owned window and put it above every non-topmost window.

    Windows may refuse any of these calls (foreground locks, missing user32);
    the point check that follows decides whether the window is reachable.
    """
    if user32 is None:
        user32 = getattr(getattr(ctypes, "windll", None), "user32", None)
    handle = ctypes.c_void_p(hwnd)
    for name, args in (
        ("ShowWindow", (handle, 9)),  # SW_RESTORE
        # HWND_TOPMOST; SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
        ("SetWindowPos", (handle, ctypes.c_void_p(-1), 0, 0, 0, 0, 0x0043)),
        ("SetForegroundWindow", (handle,)),
    ):
        try:
            getattr(user32, name)(*args)
        except (AttributeError, OSError):
            pass


def _wpf_points_ready(auto, items: list[Any], pid: int) -> tuple[bool, str]:
    """Require the points used by the tests to hit their owned rendered rows."""
    for index, item in enumerate(items):
        try:
            children = item.GetChildren()
            if not children:
                return False, f"row={index} has no first cell"
            rect = children[0].BoundingRectangle
            bounds = (rect.left, rect.top, rect.right, rect.bottom)
            if rect.right <= rect.left or rect.bottom <= rect.top:
                return False, f"row={index} has empty cell bounds={bounds}"
            point = ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
            hit = auto.ControlFromPoint(*point)
            if hit is None:
                return False, f"row={index} bounds={bounds} point={point} has no hit"
            hit_pid, hit_type = hit.ProcessId, hit.ControlTypeName
            try:
                hit_name = str(hit.Name or "")[:60]
            except Exception:  # The occluder's name is only a diagnostic.
                hit_name = "<unreadable>"
            detail = (
                f"row={index} bounds={bounds} point={point} "
                f"hit_pid={hit_pid} hit_type={hit_type} hit_name={hit_name!r}"
            )
            if hit_pid != pid:
                return False, detail + " is outside the owned process"
            current = hit
            for _ in range(16):
                if auto.ControlsAreSame(current, item):
                    break
                current = current.GetParentControl()
                if current is None:
                    return False, detail + " is outside the expected row"
            else:
                return False, detail + " ancestry did not reach the expected row"
        except Exception as exc:
            return False, f"row={index} point discovery failed ({type(exc).__name__})"
    return True, f"all {len(items)} first-cell points hit their owned rows"


@pytest.fixture
def wpf_worklist(tmp_path: Path):
    if sys.platform != "win32" or os.environ.get("OPENADAPT_TEST_WINDOWS_UIA") != "1":
        pytest.skip("set OPENADAPT_TEST_WINDOWS_UIA=1 on Windows")
    auto = pytest.importorskip("uiautomation")
    script = tmp_path / "worklist.ps1"
    script.write_text(_WPF_APP, encoding="utf-8")
    procs: list[subprocess.Popen] = []

    with ExitStack() as owned:

        def start(rows: list[dict[str, Any]]) -> list[Any]:
            prefix = tmp_path / f"worklist-{len(procs)}"
            ready = prefix.with_suffix(".ready.json")
            stdout_path, stderr_path = (
                prefix.with_suffix(".stdout"),
                prefix.with_suffix(".stderr"),
            )
            stdout = owned.enter_context(stdout_path.open("wb"))
            stderr = owned.enter_context(stderr_path.open("wb"))
            proc = subprocess.Popen(
                [
                    "powershell",
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-STA",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(script),
                    "-RowsJson",
                    json.dumps(rows),
                    "-ReadyPath",
                    str(ready),
                ],
                stdout=stdout,
                stderr=stderr,
            )
            procs.append(proc)
            owned.callback(stop_owned_process, proc)
            latest_probe_state = "not_attempted"

            def items_from_owned_window(hwnd: int) -> Optional[list[Any]]:
                nonlocal latest_probe_state
                # Reset on every attempt so an earlier point cannot describe
                # a later missing window/list or failed discovery stage.
                latest_probe_state = "window_lookup"
                window = auto.ControlFromHandle(hwnd)
                if window is None:
                    latest_probe_state = "window_missing"
                    return None
                latest_probe_state = "window_identity"
                if window.ProcessId != proc.pid or window.Name != TITLE:
                    raise ValueError(
                        "rendered HWND does not identify the owned worklist"
                    )
                latest_probe_state = "list_lookup"
                listing = window.ListControl(searchDepth=3)
                latest_probe_state = "list_existence"
                if not listing.Exists(0, 0):
                    latest_probe_state = "list_missing"
                    return None
                latest_probe_state = "row_enumeration"
                items = [
                    child
                    for child in listing.GetChildren()
                    if child.ControlTypeName == "ListItemControl"
                ]
                if len(items) != len(rows):
                    latest_probe_state = f"row_count_mismatch: UIA exposes {len(items)} of {len(rows)} rows"
                    return None
                latest_probe_state = "point_discovery"
                _raise_windows_hwnd(hwnd)
                ready, point_detail = _wpf_points_ready(auto, items, proc.pid)
                outcome = "points_ready" if ready else "points_unproven"
                latest_probe_state = f"{outcome}: {point_detail}"
                return items if ready else None

            # One startup budget inside the existing 180s test limit leaves
            # 60s for the unchanged census assertions and owned cleanup.
            try:
                return wait_for_rendered_items(
                    proc,
                    ready,
                    len(rows),
                    items_from_owned_window,
                    stdout_path,
                    stderr_path,
                    timeout_s=120.0,
                )
            except NativeAppStartupError as exc:
                raise NativeAppStartupError(
                    f"{exc}; latest_probe_state={latest_probe_state}"
                ) from exc

        yield auto, start


def _first_cell_center(item: Any) -> tuple[int, int]:
    cell = item.GetChildren()[0]
    rect = cell.BoundingRectangle
    return (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2


def test_windows_wpf_identical_rows_are_ambiguous(wpf_worklist) -> None:
    from openadapt_flow.backends.win_agent import server

    auto, start = wpf_worklist
    items = start(
        [
            {"cells": SAME.split(" ", 2), "id": ""},
            {"cells": SAME.split(" ", 2), "id": ""},
            {"cells": OTHER.split(" ", 2), "id": ""},
        ]
    )
    with auto.UIAutomationInitializerInThread():
        census = server._identity_candidates_at(auto, *_first_cell_center(items[1]))
    assert _decide(census) == CensusDecision("ambiguous", 2), census


def test_windows_wpf_record_ids_pick_the_recorded_row(wpf_worklist) -> None:
    from openadapt_flow.backends.win_agent import server

    auto, start = wpf_worklist
    items = start(
        [
            {"cells": SAME.split(" ", 2), "id": "chart-1002"},
            {"cells": SAME.split(" ", 2), "id": "chart-1001"},
        ]
    )
    with auto.UIAutomationInitializerInThread():
        census = server._identity_candidates_at(auto, *_first_cell_center(items[0]))
        unique = server._identity_candidates_at(auto, *_first_cell_center(items[1]))
    decision = _decide(census, "automation-id=chart-1001")
    assert decision.verdict == "retarget", census
    assert decision.offset is not None and decision.offset[1] > 0
    assert _decide(unique, "automation-id=chart-1001").verdict == "unique"


def test_windows_wpf_unique_row_runs(wpf_worklist) -> None:
    from openadapt_flow.backends.win_agent import server

    auto, start = wpf_worklist
    items = start(
        [
            {"cells": SAME.split(" ", 2), "id": ""},
            {"cells": OTHER.split(" ", 2), "id": ""},
        ]
    )
    with auto.UIAutomationInitializerInThread():
        point = _first_cell_center(items[1])
        census = server._identity_candidates_at(auto, *point)
        text = server._structured_text_at(auto, *point)
    assert text, "the identity check reads no row text from this list"
    assert _decide(census) == CensusDecision("unique", 1), census


# -- macOS (NSTableView + AX) --------------------------------------------------

_SWIFT_APP = Path(__file__).parent / "native_apps" / "Worklist.swift"


def _on_screen(pid: int) -> bool:
    import Quartz

    windows = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID
    )
    return any(
        w.get("kCGWindowOwnerPID") == pid and w.get("kCGWindowName") == TITLE
        for w in windows
    )


@pytest.fixture
def cocoa_worklist(tmp_path: Path):
    if sys.platform != "darwin" or os.environ.get("OPENADAPT_TEST_MACOS_AX") != "1":
        pytest.skip("set OPENADAPT_TEST_MACOS_AX=1 on macOS")
    services = pytest.importorskip("ApplicationServices")
    pytest.importorskip("Quartz")
    if not services.AXIsProcessTrusted():
        pytest.skip("this process has no Accessibility access")
    from openadapt_flow.backends.macos_backend import QuartzMacAXClient, _AXTreeView

    binary = tmp_path / "worklist"
    built = subprocess.run(
        ["swiftc", "-O", "-o", str(binary), str(_SWIFT_APP)],
        capture_output=True,
        text=True,
        timeout=170,
    )
    if built.returncode != 0:
        pytest.skip(f"swiftc could not build the table app: {built.stderr[-400:]}")
    procs: list[subprocess.Popen] = []
    client = QuartzMacAXClient()

    def start(rows: list[dict[str, str]]) -> tuple[int, list[tuple[float, float]]]:
        proc = subprocess.Popen([str(binary), json.dumps(rows), TITLE])
        procs.append(proc)
        view = _AXTreeView(client)

        def row_centers() -> Optional[list[tuple[float, float]]]:
            window = client._window_element(proc.pid, TITLE)
            if window is None:
                return None
            stack, found = [window], []
            while stack:
                node = stack.pop()
                if view.role(node) == "AXRow":
                    bounds = client._bounds(node)
                    if bounds is not None:
                        found.append((bounds[0] + 20, bounds[1] + bounds[3] / 2))
                    continue
                stack.extend(view.children(node))
            return (
                sorted(found, key=lambda p: p[1]) if len(found) == len(rows) else None
            )

        try:
            return proc.pid, _wait(row_centers)
        except AssertionError:
            if _on_screen(proc.pid):
                # The window is on screen but AX lists no window for it: this
                # session's Accessibility access is degraded (AX answers with
                # the application element), so nothing can be read.
                pytest.skip("AX lists no windows in this session; cannot read the app")
            raise

    yield client, start
    for proc in procs:
        proc.kill()


def _ax_trail(client: Any, pid: int, x: float, y: float) -> list[Any]:
    """Roles and text from the element at (x, y) up to its window, for a
    failure message."""

    from ApplicationServices import (
        AXUIElementCopyElementAtPosition,
        AXUIElementCreateApplication,
    )

    from openadapt_flow.backends.macos_backend import _AXTreeView

    view = _AXTreeView(client)
    _err, node = AXUIElementCopyElementAtPosition(
        AXUIElementCreateApplication(pid), float(x), float(y), None
    )
    trail = []
    for _ in range(10):
        if node is None:
            break
        trail.append((view.role(node), client._text(node), view.id_attributes(node)))
        node = view.parent(node)
    return trail


def test_macos_table_identical_rows_are_ambiguous(cocoa_worklist) -> None:
    client, start = cocoa_worklist
    pid, centers = start(
        [{"text": SAME, "id": ""}, {"text": SAME, "id": ""}, {"text": OTHER, "id": ""}]
    )
    census = client.row_census(pid, TITLE, *centers[1], limit=4000)
    assert _decide(census) == CensusDecision("ambiguous", 2), (
        census,
        _ax_trail(client, pid, *centers[1]),
    )


def test_macos_table_record_ids_pick_the_recorded_row(cocoa_worklist) -> None:
    client, start = cocoa_worklist
    pid, centers = start(
        [{"text": SAME, "id": "chart-1002"}, {"text": SAME, "id": "chart-1001"}]
    )
    census = client.row_census(pid, TITLE, *centers[0], limit=4000)
    decision = _decide(census, "ax-identifier=chart-1001")
    assert decision.verdict == "retarget", (census, _ax_trail(client, pid, *centers[0]))
    assert decision.offset is not None and decision.offset[1] > 0


def test_macos_table_unique_row_runs(cocoa_worklist) -> None:
    client, start = cocoa_worklist
    pid, centers = start([{"text": SAME, "id": ""}, {"text": OTHER, "id": ""}])
    census = client.row_census(pid, TITLE, *centers[1], limit=4000)
    assert _decide(census) == CensusDecision("unique", 1), (
        census,
        _ax_trail(client, pid, *centers[1]),
    )
