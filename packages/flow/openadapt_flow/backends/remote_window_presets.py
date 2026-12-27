"""Data-driven host-window remote-desktop presets (Windows App / AVD, mstsc, Citrix).

All remote-desktop client windows (Microsoft Windows App for Windows 365 /
Azure Virtual Desktop, stock Remote Desktop Connection ``mstsc.exe``, Citrix
Workspace ``wfica32.exe``, and Parallels Client) share the exact same
pixel-only, zero-in-guest architecture: :class:`RemoteDisplayBackend` running
strictly outside the VDI on the operator's host machine.

Following the generality rule (no per-app code in the engine), client-window
owner names, class hints, and AVC444/H.264 settle defaults live here as pure
declarative data (:data:`REMOTE_WINDOW_PRESETS`) consumed by
:class:`HostWindowRemoteBackend` and :func:`list_host_windows`.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from openadapt_flow.backends.remote_display import (
    DEFAULT_FRAME_SETTLE_MAX_MEAN_DELTA,
    DEFAULT_FRAME_SETTLE_POLL_S,
    RemoteDisplayBackend,
    RemoteDisplayError,
    WindowClient,
    WindowInfo,
    _default_window_client,
)
from openadapt_flow.runtime.human_yield import HumanYieldMonitor
from openadapt_flow.runtime.session_workspace import SessionIdentity, SessionWorkspace


@dataclass(frozen=True)
class RemoteWindowPreset:
    """Declarative host-window attachment profile for a remote desktop client."""

    name: str
    display_name: str
    owners_by_platform: dict[str, tuple[str, ...]]
    ignored_titles: tuple[str, ...] = ()
    min_client_size: tuple[int, int] = (320, 200)
    hover_jitter_tolerance_px: int = 2
    frame_settle_max_wait_s: float = 1.5
    frame_settle_poll_s: float = DEFAULT_FRAME_SETTLE_POLL_S
    frame_settle_max_mean_delta: float = DEFAULT_FRAME_SETTLE_MAX_MEAN_DELTA

    def owners_for(self, platform: Optional[str] = None) -> tuple[str, ...]:
        plat = platform or sys.platform
        key = (
            "win32"
            if plat.startswith("win")
            else ("darwin" if plat == "darwin" else "linux")
        )
        return self.owners_by_platform.get(key, ())

    def accepts_window(self, win: WindowInfo) -> bool:
        """Return False for launcher/connection dialogs that aren't a VDI session."""
        norm_title = (win.title or "").strip().lower()
        if any(norm_title == t.strip().lower() for t in self.ignored_titles):
            return False
        _, _, w, h = win.bounds
        min_w, min_h = self.min_client_size
        if w < min_w or h < min_h:
            return False
        return True


#: Declarative registry of supported outside-VDI host-window remote clients.
REMOTE_WINDOW_PRESETS: dict[str, RemoteWindowPreset] = {
    "windows_app": RemoteWindowPreset(
        name="windows_app",
        display_name="Microsoft Windows App (Windows 365 / Azure Virtual Desktop)",
        owners_by_platform={
            # Microsoft Windows App (Store/MSIX) and its underlying RDP client
            # process (msrdc.exe) for Windows 365 Cloud PC and AVD sessions.
            "win32": ("WindowsApp", "msrdc"),
            "darwin": ("Windows App", "Microsoft Remote Desktop"),
            "linux": ("xfreerdp",),
        },
        hover_jitter_tolerance_px=2,
        frame_settle_max_wait_s=1.5,
    ),
    "mstsc": RemoteWindowPreset(
        name="mstsc",
        display_name="Windows Remote Desktop Connection (mstsc.exe)",
        owners_by_platform={
            "win32": ("mstsc",),
            "darwin": ("Microsoft Remote Desktop", "Windows App"),
            "linux": ("xfreerdp",),
        },
        # Exclude the bare launcher/connection dialog ("Remote Desktop Connection");
        # live RDP sessions include the target host ("<host> - Remote Desktop Connection").
        ignored_titles=("Remote Desktop Connection",),
        hover_jitter_tolerance_px=2,
        frame_settle_max_wait_s=1.5,
    ),
    "citrix": RemoteWindowPreset(
        name="citrix",
        display_name="Citrix Workspace / Viewer",
        owners_by_platform={
            "win32": ("wfica32", "CDViewer"),
            "darwin": ("Citrix Viewer",),
            "linux": ("Citrix Viewer", "wfica"),
        },
        hover_jitter_tolerance_px=2,
        frame_settle_max_wait_s=1.5,
    ),
    "parallels": RemoteWindowPreset(
        name="parallels",
        display_name="Parallels Client / Desktop",
        owners_by_platform={
            "win32": ("prl_client_app",),
            "darwin": ("Parallels Desktop", "Parallels Client"),
            "linux": ("prl_client_app",),
        },
        hover_jitter_tolerance_px=2,
        frame_settle_max_wait_s=1.5,
    ),
}


def get_remote_window_preset(name: str) -> RemoteWindowPreset:
    """Look up a preset by canonical name or raise ``ValueError``."""
    key = name.strip().lower().replace("-", "_")
    if key in ("avd", "windows365", "w365", "msrdc"):
        key = "windows_app"
    preset = REMOTE_WINDOW_PRESETS.get(key)
    if preset is None:
        valid = ", ".join(sorted(REMOTE_WINDOW_PRESETS))
        raise ValueError(
            f"unknown remote window preset {name!r} (expected one of: {valid})"
        )
    return preset


def list_host_windows(
    client: Optional[WindowClient] = None,
    *,
    preset: Optional[str] = None,
    platform: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Inventory candidate host windows for one preset or all known presets.

    Returns a list of JSON-serializable dicts so operators (or Desktop UI) can
    pick an exact ``owner`` + ``title`` for unambiguous VDI attachment.
    """
    wc = client if client is not None else _default_window_client()
    presets: Sequence[RemoteWindowPreset] = (
        [get_remote_window_preset(preset)]
        if preset is not None
        else list(REMOTE_WINDOW_PRESETS.values())
    )
    seen: set[tuple[int, int]] = set()
    inventory: list[dict[str, Any]] = []
    for p in presets:
        for owner in p.owners_for(platform):
            try:
                matches = wc.find_windows(owner, None)
            except (OSError, RuntimeError, ValueError):
                continue
            for win in matches:
                if not p.accepts_window(win):
                    continue
                key = (int(win.pid), int(win.window_id))
                if key in seen:
                    continue
                seen.add(key)
                inventory.append(
                    {
                        "preset": p.name,
                        "owner": win.owner,
                        "title": win.title,
                        "pid": win.pid,
                        "window_id": win.window_id,
                        "bounds": list(win.bounds),
                        "on_screen": win.on_screen,
                        "session_id": SessionIdentity.from_target(
                            preset=p.name,
                            window_owner=win.owner,
                            window_title=win.title,
                        ).session_id,
                    }
                )
    return inventory


def resolve_preset_owner(
    client: WindowClient,
    preset: RemoteWindowPreset,
    *,
    window_title: Optional[str] = None,
    platform: Optional[str] = None,
) -> str:
    """Resolve the single matching owner process among a preset's candidates.

    Never guesses between multiple matching windows: if two or more windows
    match across candidate owners, raises :class:`RemoteDisplayError` asking
    the operator to pass an exact ``window_title``.
    """
    candidates = preset.owners_for(platform)
    if not candidates:
        raise RemoteDisplayError(
            f"preset {preset.name!r} has no configured window owners for "
            f"platform {platform or sys.platform!r}"
        )

    matched_owners: list[tuple[str, WindowInfo]] = []
    for owner in candidates:
        for win in client.find_windows(owner, window_title):
            if window_title is None and not preset.accepts_window(win):
                continue
            matched_owners.append((owner, win))

    if len(matched_owners) == 1:
        return matched_owners[0][0]
    if len(matched_owners) > 1:
        titles = ", ".join(repr(w.title) for _, w in matched_owners[:5])
        raise RemoteDisplayError(
            f"ambiguous {preset.display_name} target: {len(matched_owners)} "
            f"windows matched ({titles}); pass an exact window_title to "
            "disambiguate"
        )
    # Zero matches right now: bind to the primary owner so subsequent
    # _resolve_window() raises the standard WindowNotFound error when used.
    return candidates[0]


class HostWindowRemoteBackend(RemoteDisplayBackend):
    """General-purpose outside-VDI host-window backend for Windows App, mstsc, and Citrix.

    Extends :class:`RemoteDisplayBackend` with:
    * Declarative preset resolution (``windows_app`` / ``mstsc`` / ``citrix`` /
      ``parallels``), requiring zero components inside the remote VDI.
    * AVC444/H.264 defaults (``hover_jitter_tolerance_px=2`` bounded inside the
      target box, and bounded ``wait_for_frame_settle`` before identity checks).
    * Optional :class:`HumanYieldMonitor` checked before every input burst.
    * Optional :class:`SessionWorkspace` binding for strict multi-VDI isolation.
    """

    def __init__(
        self,
        client: Optional[WindowClient] = None,
        *,
        preset: str = "windows_app",
        owner_substr: Optional[str] = None,
        window_title: Optional[str] = None,
        hover_jitter_tolerance_px: Optional[int] = None,
        frame_settle_max_wait_s: Optional[float] = None,
        yield_monitor: Optional[HumanYieldMonitor] = None,
        session_workspace: Optional[SessionWorkspace] = None,
        platform: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        self._preset = get_remote_window_preset(preset)
        wc = client if client is not None else _default_window_client()
        owner = (
            owner_substr.strip()
            if owner_substr and owner_substr.strip()
            else resolve_preset_owner(
                wc,
                self._preset,
                window_title=window_title,
                platform=platform,
            )
        )
        jitter = (
            self._preset.hover_jitter_tolerance_px
            if hover_jitter_tolerance_px is None
            else int(hover_jitter_tolerance_px)
        )
        self._frame_settle_max_wait_s = (
            self._preset.frame_settle_max_wait_s
            if frame_settle_max_wait_s is None
            else float(frame_settle_max_wait_s)
        )
        self._session_workspace = session_workspace
        self._session_identity = (
            session_workspace.identity
            if session_workspace is not None
            else SessionIdentity.from_target(
                preset=self._preset.name,
                window_owner=owner,
                window_title=window_title,
            )
        )
        super().__init__(
            wc,
            owner_substr=owner,
            title_substr=window_title,
            hover_jitter_tolerance_px=jitter,
            yield_monitor=yield_monitor,
            **kwargs,
        )

    @property
    def preset(self) -> RemoteWindowPreset:
        return self._preset

    @property
    def workspace_identity(self) -> SessionIdentity:
        return self._session_identity

    @property
    def session_workspace(self) -> Optional[SessionWorkspace]:
        return self._session_workspace

    def capture_settled_frame(
        self,
        *,
        max_wait_s: Optional[float] = None,
        poll_interval_s: Optional[float] = None,
        max_mean_delta: Optional[float] = None,
    ) -> bytes:
        """Capture a screenshot after bounded AVC444/H.264 settle polling.

        Checks ``yield_monitor`` before polling so physical preemption aborts
        immediately even while waiting for a remote frame to settle.
        """
        if self._yield_monitor is not None:
            self._yield_monitor.check_or_raise()
        res = self.wait_for_frame_settle(
            max_wait_s=(
                self._frame_settle_max_wait_s
                if max_wait_s is None
                else float(max_wait_s)
            ),
            poll_interval_s=(
                self._preset.frame_settle_poll_s
                if poll_interval_s is None
                else float(poll_interval_s)
            ),
            max_mean_delta=(
                self._preset.frame_settle_max_mean_delta
                if max_mean_delta is None
                else float(max_mean_delta)
            ),
        )
        return res.frame_png
