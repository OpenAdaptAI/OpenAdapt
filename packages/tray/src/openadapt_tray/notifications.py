"""Cross-platform notification manager for OpenAdapt Tray.

This module provides a unified notification interface using desktop-notifier
for modern, native notifications across all platforms.
"""

import asyncio
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

_DELIVERY_CONFIRMATION_TIMEOUT_SECONDS = 5

# Static AppleScript template invoked via ``osascript -e <script> -- <body> <title>``.
# Zero string interpolation prevents AppleScript command injection.
_MACOS_NOTIFICATION_SCRIPT = (
    "on run argv\n"
    "    display notification (item 1 of argv) with title (item 2 of argv)\n"
    "end run"
)

# Static PowerShell script reading title/body from subprocess environment
# variables so ``$(...)``, quotes, and XML characters can never be injected.
_WINDOWS_TOAST_SCRIPT = (
    "[Windows.UI.Notifications.ToastNotificationManager, "
    "Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\n"
    "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
    "ContentType = WindowsRuntime] | Out-Null\n"
    "$title = [System.Security.SecurityElement]::Escape($env:OA_NOTIFY_TITLE)\n"
    "$body = [System.Security.SecurityElement]::Escape($env:OA_NOTIFY_BODY)\n"
    '$template = \'<toast><visual><binding template="ToastText02">'
    '<text id="1">\' + $title + \'</text><text id="2">\' + $body + '
    "'</text></binding></visual></toast>'\n"
    "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
    "$xml.LoadXml($template)\n"
    "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)\n"
    "[Windows.UI.Notifications.ToastNotificationManager]::"
    'CreateToastNotifier("OpenAdapt").Show($toast)'
)

try:
    from desktop_notifier import Button, DesktopNotifier, ReplyField, Urgency

    DESKTOP_NOTIFIER_AVAILABLE = True
except ImportError:
    DESKTOP_NOTIFIER_AVAILABLE = False


class NotificationManager:
    """Cross-platform notification manager using desktop-notifier.

    This class provides a clean API for showing notifications with support for:
    - Titles and bodies
    - Icons
    - Click callbacks
    - Action buttons (platform dependent)
    - Reply fields (platform dependent)
    - Duration control

    Falls back to platform-specific implementations if desktop-notifier is unavailable.
    """

    def __init__(self):
        """Initialize the notification manager."""
        self._backend = self._detect_backend()
        self._tray_icon = None  # Set by TrayApplication for Windows fallback

        # Initialize desktop-notifier if available
        if DESKTOP_NOTIFIER_AVAILABLE and self._backend == "desktop-notifier":
            self._notifier = DesktopNotifier(
                app_name="OpenAdapt",
                notification_limit=10,  # Keep recent notifications
            )
            # Create event loop for async operations
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                self._loop = asyncio.new_event_loop()
                asyncio.set_event_loop(self._loop)
        else:
            self._notifier = None
            self._loop = None

    def _detect_backend(self) -> str:
        """Detect best notification backend for platform.

        Returns:
            Backend name: "desktop-notifier", "macos", "windows", or "linux"
        """
        if not DESKTOP_NOTIFIER_AVAILABLE:
            # Fall back to legacy implementations
            if sys.platform == "darwin":
                return "macos"
            elif sys.platform == "win32":
                return "windows"
            else:
                return "linux"

        # On macOS, check if running from app bundle
        if sys.platform == "darwin":
            # Check both APP_BUNDLE env var and actual bundle structure
            is_app_bundle = os.environ.get("APP_BUNDLE") or "Contents/MacOS" in str(
                Path(__file__).resolve()
            )
            if not is_app_bundle:
                # desktop-notifier reaches macOS Notification Center only from
                # an app bundle; elsewhere it swaps in a backend that drops
                # every notification. A pip-installed tray is not a bundle, so
                # it uses AppleScript.
                return "macos"

        # Use desktop-notifier on all platforms
        return "desktop-notifier"

    def set_tray_icon(self, icon) -> None:
        """Set the pystray icon for Windows fallback notifications.

        Args:
            icon: pystray.Icon instance.
        """
        self._tray_icon = icon

    def show(
        self,
        title: str,
        body: str,
        icon_path: str | None = None,
        duration_ms: int = 5000,
        on_clicked: Callable | None = None,
        urgency: str = "normal",
        buttons: list | None = None,
        reply_field: str | None = None,
    ) -> bool:
        """Show a notification.

        Args:
            title: Notification title.
            body: Notification body text.
            icon_path: Optional path to icon image.
            duration_ms: Notification duration in milliseconds (advisory).
            on_clicked: Optional callback when notification is clicked.
            urgency: Notification urgency: "low", "normal", or "critical".
            buttons: Optional list of button labels for interactive notifications.
            reply_field: Optional placeholder text for reply field (macOS only).

        Returns:
            True if notification was shown successfully.
        """
        try:
            if self._backend == "desktop-notifier":
                return self._show_desktop_notifier(
                    title, body, icon_path, on_clicked, urgency, buttons, reply_field
                )
            elif self._backend == "macos":
                return self._show_macos(title, body)
            elif self._backend == "windows":
                return self._show_windows(title, body, icon_path, duration_ms)
            else:
                return self._show_linux(title, body, icon_path)
        except Exception as e:
            print(f"Failed to show notification: {e}")
            return False

    def _show_desktop_notifier(
        self,
        title: str,
        body: str,
        icon_path: str | None,
        on_clicked: Callable | None,
        urgency: str,
        buttons: list | None,
        reply_field: str | None,
    ) -> bool:
        """Show notification using desktop-notifier.

        Args:
            title: Notification title.
            body: Notification body text.
            icon_path: Optional path to icon image.
            on_clicked: Optional callback when notification is clicked.
            urgency: Notification urgency level.
            buttons: Optional list of button labels.
            reply_field: Optional placeholder text for reply field.

        Returns:
            True if successful.
        """
        if not self._notifier or not self._loop:
            return False

        # Map urgency string to enum
        urgency_map = {
            "low": Urgency.Low,
            "normal": Urgency.Normal,
            "critical": Urgency.Critical,
        }
        urgency_level = urgency_map.get(urgency.lower(), Urgency.Normal)

        # Convert icon path to Path object if provided
        icon = Path(icon_path) if icon_path else None

        # Create button objects if provided
        button_objects = None
        if buttons:
            button_objects = [Button(label) for label in buttons]

        # Create reply field object if provided
        reply_field_object = None
        if reply_field:
            reply_field_object = ReplyField(title=reply_field, button_title="Send")

        # Show the notification and confirm that the backend accepted it. A queued
        # coroutine is not delivery: callers use this result to decide whether a
        # failed notification must be retried.
        try:
            if self._loop.is_running():
                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    running_loop = None

                if running_loop is self._loop:
                    print(
                        "desktop-notifier sync API cannot confirm delivery from "
                        "its running event-loop thread"
                    )
                    return False

                future = asyncio.run_coroutine_threadsafe(
                    self._notifier.send(
                        title=title,
                        message=body,
                        icon=icon,
                        urgency=urgency_level,
                        buttons=button_objects,
                        reply_field=reply_field_object,
                        on_clicked=on_clicked,
                    ),
                    self._loop,
                )
                try:
                    future.result(timeout=_DELIVERY_CONFIRMATION_TIMEOUT_SECONDS)
                except Exception:
                    future.cancel()
                    raise
            else:
                self._loop.run_until_complete(
                    self._notifier.send(
                        title=title,
                        message=body,
                        icon=icon,
                        urgency=urgency_level,
                        buttons=button_objects,
                        reply_field=reply_field_object,
                        on_clicked=on_clicked,
                    )
                )
            return True
        except Exception as e:
            print(f"desktop-notifier error: {e}")
            return False

    def _show_macos(self, title: str, body: str) -> bool:
        """Show notification on macOS using AppleScript (fallback).

        Args:
            title: Notification title.
            body: Notification body text.

        Returns:
            True if successful.
        """
        result = subprocess.run(
            ["osascript", "-e", _MACOS_NOTIFICATION_SCRIPT, "--", body, title],
            capture_output=True,
            timeout=5,
            check=False,  # returncode is the success signal we return below
        )
        return result.returncode == 0

    def _show_windows(
        self,
        title: str,
        body: str,
        icon_path: str | None,
        duration_ms: int,
    ) -> bool:
        """Show notification on Windows using pystray's built-in notify (fallback).

        Args:
            title: Notification title.
            body: Notification body text.
            icon_path: Optional path to icon image.
            duration_ms: Notification duration in milliseconds.

        Returns:
            True if successful.
        """
        if self._tray_icon is not None:
            try:
                self._tray_icon.notify(body, title)
                return True
            except Exception as e:
                # Deliberate fall-through to the PowerShell toast below, but say
                # why -- a silent pass made a broken pystray balloon look like a
                # missing tray icon.
                print(f"pystray notify failed, falling back to toast: {e}")

        # Fallback to Windows toast notification via PowerShell
        try:
            env = os.environ.copy()
            env["OA_NOTIFY_TITLE"] = title
            env["OA_NOTIFY_BODY"] = body
            result = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    _WINDOWS_TOAST_SCRIPT,
                ],
                capture_output=True,
                timeout=10,
                check=False,  # returncode is the success signal we return below
                env=env,
            )
            # Previously this returned True unconditionally, so a PowerShell
            # failure (WinRT unavailable, execution policy, missing toast
            # notifier) was reported to the caller as a delivered notification.
            # The macOS and Linux paths have always checked returncode.
            if result.returncode != 0:
                print(
                    "Windows toast notification failed "
                    f"(exit {result.returncode}): {result.stderr}"
                )
                return False
            return True
        except Exception as e:
            print(f"Windows toast notification failed: {e}")
            return False

    def _show_linux(
        self,
        title: str,
        body: str,
        icon_path: str | None,
    ) -> bool:
        """Show notification on Linux using notify-send (fallback).

        Args:
            title: Notification title.
            body: Notification body text.
            icon_path: Optional path to icon image.

        Returns:
            True if successful.
        """
        cmd = ["notify-send", title, body]
        if icon_path:
            cmd.extend(["-i", icon_path])

        result = subprocess.run(
            cmd,
            capture_output=True,
            timeout=5,
            check=False,  # returncode is the success signal we return below
        )
        return result.returncode == 0

    async def show_async(
        self,
        title: str,
        body: str,
        icon_path: str | None = None,
        on_clicked: Callable | None = None,
        urgency: str = "normal",
        buttons: list | None = None,
        reply_field: str | None = None,
    ) -> bool:
        """Show a notification asynchronously (desktop-notifier only).

        This is useful when called from async contexts. For most use cases,
        use the synchronous show() method instead.

        Args:
            title: Notification title.
            body: Notification body text.
            icon_path: Optional path to icon image.
            on_clicked: Optional callback when notification is clicked.
            urgency: Notification urgency: "low", "normal", or "critical".
            buttons: Optional list of button labels for interactive notifications.
            reply_field: Optional placeholder text for reply field (macOS only).

        Returns:
            True if notification was shown successfully.
        """
        if self._backend != "desktop-notifier" or not self._notifier:
            # Fall back to synchronous version for non-desktop-notifier backends
            return self.show(title, body, icon_path, on_clicked=on_clicked)

        # Map urgency string to enum
        urgency_map = {
            "low": Urgency.Low,
            "normal": Urgency.Normal,
            "critical": Urgency.Critical,
        }
        urgency_level = urgency_map.get(urgency.lower(), Urgency.Normal)

        # Convert icon path to Path object if provided
        icon = Path(icon_path) if icon_path else None

        # Create button objects if provided
        button_objects = None
        if buttons:
            button_objects = [Button(label) for label in buttons]

        # Create reply field object if provided
        reply_field_object = None
        if reply_field:
            reply_field_object = ReplyField(title=reply_field, button_title="Send")

        try:
            await self._notifier.send(
                title=title,
                message=body,
                icon=icon,
                urgency=urgency_level,
                buttons=button_objects,
                reply_field=reply_field_object,
                on_clicked=on_clicked,
            )
            return True
        except Exception as e:
            print(f"Failed to show async notification: {e}")
            return False

    def cleanup(self) -> None:
        """Cleanup notification resources.

        Call this when shutting down the application to ensure
        proper cleanup of async resources.
        """
        if self._loop and not self._loop.is_closed():
            try:
                # Cancel any pending tasks
                pending = asyncio.all_tasks(self._loop)
                for task in pending:
                    task.cancel()
                # Close the loop
                self._loop.close()
            except Exception as e:
                print(f"Error during notification cleanup: {e}")
