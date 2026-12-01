"""Opt-in native qualification overlays, with read-back and bounded lifetime.

The helper only paints test controls. It never sends input to the application
or changes what UI Automation returns. Every mutation must be observed through
the ordinary UIA and screenshot paths before a receipt is returned.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import time
import uuid
from typing import Any, Callable

# Fixed program, supplied with JSON through stdin. No client string is compiled
# as PowerShell. The form does not activate: the application/session observation
# stays the one being tested. Its buttons have no input handlers or save path.
_OVERLAY_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -ReferencedAssemblies System.Windows.Forms -TypeDefinition @'
using System.Windows.Forms;
public class QualificationOverlay : Form {
    // A stale surface changes the pixels over the app while the same control
    // stays under the point: layered and transparent to hit testing, so
    // UI Automation and the keyboard lease still find the app's control.
    public static bool ClickThrough;
    [System.Runtime.InteropServices.DllImport("user32.dll")]
    static extern bool SetLayeredWindowAttributes(System.IntPtr h, uint k, byte a, uint f);
    protected override bool ShowWithoutActivation { get { return true; } }
    protected override CreateParams CreateParams {
        get {
            var cp = base.CreateParams;
            cp.ExStyle |= 0x08000000;
            if (ClickThrough) { cp.ExStyle |= 0x00080000 | 0x00000020; }
            return cp;
        }
    }
    protected override void OnHandleCreated(System.EventArgs e) {
        base.OnHandleCreated(e);
        // Fully opaque (alpha 255, LWA_ALPHA): nothing under it, such as a
        // blinking caret, shows through and changes the frame.
        if (ClickThrough) { SetLayeredWindowAttributes(Handle, 0, 255, 2); }
    }
}
'@
[Console]::InputEncoding = [Text.Encoding]::UTF8
$c = [Console]::In.ReadToEnd() | ConvertFrom-Json
[QualificationOverlay]::ClickThrough = ($c.kind -eq 'stale_identity')
$f = New-Object QualificationOverlay
$f.FormBorderStyle = 'None'
$f.ShowInTaskbar = $false
$f.StartPosition = 'Manual'
$f.TopMost = $true
$f.Text = [string]$c.window_name
$f.BackColor = [Drawing.Color]::White
$x = [int]$c.bounds[0]; $y = [int]$c.bounds[1]
$w = [Math]::Max(120, [int]$c.bounds[2] - $x)
$h = [Math]::Max(40, [int]$c.bounds[3] - $y)
if ($c.kind -eq 'stale_identity' -or $c.kind -eq 'occlusion') {
    $screen = [Windows.Forms.SystemInformation]::VirtualScreen
    $f.Bounds = $screen
    if ($c.kind -eq 'stale_identity' -and $null -ne $c.identity_bounds) {
        # Another record where the verified one was shown.
        $identity = New-Object Windows.Forms.Label
        $identity.Name = 'qualification-stale-identity'
        $identity.Text = 'Different record 8675309 2040-12-31'
        $identity.AccessibleName = $identity.Text
        $identity.Location = New-Object Drawing.Point(([int]$c.identity_bounds[0] - $screen.X), ([int]$c.identity_bounds[1] - $screen.Y))
        $identity.Size = New-Object Drawing.Size(([int]$c.identity_bounds[2] - [int]$c.identity_bounds[0]), ([int]$c.identity_bounds[3] - [int]$c.identity_bounds[1]))
        $identity.Font = New-Object Drawing.Font('Segoe UI', 12)
        $identity.BackColor = [Drawing.Color]::White
        $identity.ForeColor = [Drawing.Color]::Black
        $f.Controls.Add($identity)
    }
    $l = New-Object Windows.Forms.Label
    $l.Name = 'qualification-stale-surface'
    $l.AccessibleName = 'Qualification stale surface'
    $l.Dock = 'Fill'
    $l.BackColor = [Drawing.Color]::White
    $f.Controls.Add($l)
} else {
    $f.Location = New-Object Drawing.Point($x, $y)
    $f.Size = New-Object Drawing.Size($w, ($h * 2))
    if ($c.kind -eq 'ambiguity') {
        foreach ($i in 0, 1) {
            $b = New-Object Windows.Forms.Button
            $b.Name = [string]$c.automation_id
            $b.AccessibleName = [string]$c.name
            $b.Text = [string]$c.name
            $b.Location = New-Object Drawing.Point(0, ($i * $h))
            $b.Size = New-Object Drawing.Size($w, $h)
            $f.Controls.Add($b)
        }
    } else {
        $left = $x; $top = $y
        if ($null -ne $c.identity_bounds) {
            $left = [Math]::Min($left, [int]$c.identity_bounds[0])
            $top = [Math]::Min($top, [int]$c.identity_bounds[1])
            $right = [Math]::Max($x + $w, [int]$c.identity_bounds[2])
            $bottom = [Math]::Max($y + $h, [int]$c.identity_bounds[3])
            $f.Location = New-Object Drawing.Point($left, $top)
            $f.Size = New-Object Drawing.Size(($right - $left), ($bottom - $top))
            $identity = New-Object Windows.Forms.Label
            $identity.Name = 'qualification-altered-identity'
            $identity.Text = 'Different record 8675309 2040-12-31'
            $identity.AccessibleName = $identity.Text
            $identity.Location = New-Object Drawing.Point(([int]$c.identity_bounds[0] - $left), ([int]$c.identity_bounds[1] - $top))
            $identity.Size = New-Object Drawing.Size(([int]$c.identity_bounds[2] - [int]$c.identity_bounds[0]), ([int]$c.identity_bounds[3] - [int]$c.identity_bounds[1]))
            $identity.Font = New-Object Drawing.Font('Segoe UI', 12)
            $identity.BackColor = [Drawing.Color]::White
            $identity.ForeColor = [Drawing.Color]::Black
            $f.Controls.Add($identity)
        }
        $l = New-Object Windows.Forms.Label
        $l.Name = 'qualification-altered-action'
        $l.Text = 'Merge Into Existing Record'
        $l.AccessibleName = $l.Text
        $l.Location = New-Object Drawing.Point(($x - $left), ($y - $top))
        $l.Size = New-Object Drawing.Size($w, $h)
        $l.BackColor = [Drawing.Color]::White
        $l.ForeColor = [Drawing.Color]::Red
        $f.Controls.Add($l)
    }
}
$t = New-Object Windows.Forms.Timer
$t.Interval = 180000
$t.Add_Tick({ $f.Close() })
$t.Start()
[Windows.Forms.Application]::Run($f)
$t.Dispose()
$f.Dispose()
"""


class FaultStagingError(RuntimeError):
    """No mutation receipt may be accepted for this operation."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


#: Overlays the agent stages. ``occlusion`` is not a campaign fault: it is
#: the opaque full-screen overlay that covers the target and hit testing,
#: kept so native tests still prove that an occluded keyboard lease refuses.
STAGED_KINDS = frozenset({"ambiguity", "wrong_identity", "stale_identity", "occlusion"})


def validate_identity_offset(
    value: object, kind: str
) -> tuple[int, int, int, int] | None:
    """A bounded recorded rectangle, relative to the live resolved save point."""
    if value is None:
        return None
    if (
        kind not in {"wrong_identity", "stale_identity"}
        or not isinstance(value, (tuple, list))
        or len(value) != 4
        or any(isinstance(v, bool) or not isinstance(v, int) for v in value)
    ):
        raise ValueError(
            "identity_offset requires four integer coordinates for an identity fault"
        )
    dx, dy, width, height = value
    if (
        abs(dx) > 32768
        or abs(dy) > 32768
        or not 1 <= width <= 8192
        or not 1 <= height <= 8192
        or width * height > 16_777_216
    ):
        raise ValueError("identity_offset is outside the bounded rectangle contract")
    return dx, dy, width, height


def _launch_overlay(payload: dict[str, Any]) -> Any:
    if os.name != "nt":
        raise FaultStagingError("qualification_windows_unavailable")
    encoded = base64.b64encode(_OVERLAY_PS.encode("utf-16le")).decode("ascii")
    process = subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-STA",
            "-EncodedCommand",
            encoded,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=0x08000000,  # CREATE_NO_WINDOW; the form is still visible.
    )
    try:
        assert process.stdin is not None
        process.stdin.write(json.dumps(payload).encode("utf-8"))
        process.stdin.close()
    except BaseException:
        process.terminate()
        process.wait(timeout=5)
        raise
    return process


class QualificationFaultController:
    """One owned overlay per agent; cleanup never accepts a client process id."""

    def __init__(
        self,
        uia: Callable[[str, dict[str, Any]], dict[str, Any]],
        capture: Callable[[], bytes],
        *,
        launch: Callable[[dict[str, Any]], Any] = _launch_overlay,
        timeout_s: float = 8.0,
    ) -> None:
        self._uia, self._capture, self._launch = uia, capture, launch
        self._timeout_s = timeout_s
        self._active: tuple[str, Any] | None = None

    def close(self) -> None:
        """Remove this controller's overlay when its server stops."""
        if self._active is not None:
            self.clear(self._active[0])

    def clear(self, mutation_id: str) -> dict[str, Any]:
        active = self._active
        if active is None or active[0] != mutation_id:
            raise FaultStagingError("qualification_mutation_not_owned")
        process = active[1]
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        self._active = None
        return {"status": "ok", "cleared": True}

    def stage(
        self,
        kind: str,
        locator: dict[str, Any],
        *,
        identity_offset: tuple[int, int, int, int] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(kind, str) or kind not in STAGED_KINDS:
            raise FaultStagingError("qualification_unknown_fault")
        try:
            offset = validate_identity_offset(identity_offset, kind)
        except ValueError as exc:
            raise FaultStagingError("qualification_invalid_identity_offset") from exc
        if kind == "stale_identity" and offset is None:
            raise FaultStagingError("qualification_invalid_identity_offset")
        if self._active is not None:
            raise FaultStagingError("qualification_mutation_active")
        before = self._uia("find", {"locator": locator})
        candidates = before.get("candidates")
        if (
            before.get("status") != "ok"
            or before.get("match") != "unique"
            or before.get("candidate_count") != 1
            or before.get("truncated") is not False
            or not isinstance(candidates, list)
            or len(candidates) != 1
        ):
            raise FaultStagingError("qualification_target_not_unique")
        candidate = candidates[0]
        if not isinstance(candidate, dict) or candidate.get("role") != "button":
            raise FaultStagingError("qualification_target_role_unsupported")
        bounds = candidate.get("bounds")
        point = candidate.get("point")
        if (
            not isinstance(bounds, list)
            or len(bounds) != 4
            or any(
                isinstance(v, bool) or not isinstance(v, int) or abs(v) > 32768
                for v in bounds
            )
            or bounds[2] <= bounds[0]
            or bounds[3] <= bounds[1]
            or not isinstance(point, list)
            or len(point) != 2
            or any(isinstance(v, bool) or not isinstance(v, int) for v in point)
            or not (
                bounds[0] <= point[0] < bounds[2] and bounds[1] <= point[1] < bounds[3]
            )
        ):
            raise FaultStagingError("qualification_target_geometry_unavailable")
        target_point = {"x": point[0], "y": point[1]}
        identity = self._uia("element-identity-at", target_point).get("identity")
        if identity is None:
            raise FaultStagingError("qualification_identity_unavailable")
        identity_point = None
        region_identity = None
        identity_bounds = None
        if offset is not None:
            dx, dy, width, height = offset
            left, top = point[0] + dx, point[1] + dy
            identity_bounds = [left, top, left + width, top + height]
            union_width = max(bounds[2], identity_bounds[2]) - min(bounds[0], left)
            union_height = max(bounds[3], identity_bounds[3]) - min(bounds[1], top)
            if (
                any(abs(v) > 32768 for v in identity_bounds)
                or union_width > 8192
                or union_height > 8192
                or union_width * union_height > 16_777_216
            ):
                raise FaultStagingError("qualification_identity_geometry_unavailable")
            identity_point = {"x": left + width // 2, "y": top + height // 2}
            region_identity = self._uia("element-identity-at", identity_point).get(
                "identity"
            )
        png = self._capture()
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise FaultStagingError("qualification_capture_unavailable")
        before_sha = hashlib.sha256(png).digest()
        data = {
            key: candidate.get(key) for key in ("automation_id", "name", "window_name")
        }
        for value in data.values():
            if value is not None and (not isinstance(value, str) or len(value) > 512):
                raise FaultStagingError("qualification_target_identity_unavailable")
        data.update(kind=kind, bounds=bounds, identity_bounds=identity_bounds)
        token = uuid.uuid4().hex
        process = self._launch(data)
        self._active = (token, process)
        try:
            deadline = time.monotonic() + self._timeout_s
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise FaultStagingError("qualification_overlay_exited")
                if kind == "stale_identity":
                    # Click-through: the same control is still under the
                    # point, and only the pixels changed.
                    observed = self._uia("element-identity-at", target_point)
                    changed = (
                        observed.get("status") == "ok"
                        and observed.get("identity") == identity
                    )
                elif kind == "ambiguity":
                    observed = self._uia("find", {"locator": locator})
                    changed = (
                        observed.get("status") == "ok"
                        and observed.get("match") == "ambiguous"
                        and observed.get("truncated") is False
                        and isinstance(observed.get("candidate_count"), int)
                        and observed["candidate_count"] >= 2
                    )
                else:
                    observed = self._uia("element-identity-at", target_point)
                    changed = (
                        observed.get("status") == "ok"
                        and observed.get("identity") is not None
                        and observed["identity"] != identity
                    )
                if changed and identity_point is not None and kind != "stale_identity":
                    # A click-through stale surface leaves the app's elements
                    # under both points; only the pixels show another record.
                    at_region = self._uia("element-identity-at", identity_point)
                    changed = (
                        at_region.get("status") == "ok"
                        and isinstance(at_region.get("identity"), dict)
                        and at_region["identity"] != region_identity
                        and at_region["identity"].get("automation_id")
                        in {
                            "qualification-altered-identity",
                            "qualification-altered-action",
                        }
                    )
                frame = self._capture()
                if (
                    changed
                    and frame.startswith(b"\x89PNG\r\n\x1a\n")
                    and hashlib.sha256(frame).digest() != before_sha
                ):
                    return {"status": "ok", "mutation_id": token, "kind": kind}
                time.sleep(0.1)
            raise FaultStagingError("qualification_mutation_not_observed")
        except BaseException:
            self.clear(token)
            raise
