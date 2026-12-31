"""macOS-specific functionality for OpenAdapt Tray."""

import contextlib
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING

from openadapt_tray.platform.base import (
    DialogUnavailableError,
    PlatformHandler,
    run_opener,
)

if TYPE_CHECKING:
    from openadapt_tray.config import TrayConfig

# osascript exits 1 both when the user cancels a dialog AND when the script
# itself fails (no Apple-events permission, no window server). On macOS, a
# user clicking Cancel actually emits ``execution error: User canceled. (-128)``
# on stderr, so we must explicitly recognize -128 / "User canceled" as user
# cancellation rather than a dialog failure.
OSASCRIPT_ERROR_MARKER = "execution error"
OSASCRIPT_USER_CANCELED_MARKERS = ("(-128)", "user canceled", "user cancelled")

# Static AppleScript templates invoked with ``osascript -e <script> -- <argv>``.
# Passing dynamic values via ``argv`` prevents AppleScript command injection.
_PROMPT_INPUT_SCRIPT = (
    "on run argv\n"
    '    tell application "System Events"\n'
    '        display dialog (item 1 of argv) default answer "" '
    "with title (item 2 of argv)\n"
    "        return text returned of result\n"
    "    end tell\n"
    "end run"
)

_PROMPT_INPUT_HIDDEN_SCRIPT = (
    "on run argv\n"
    '    tell application "System Events"\n'
    '        display dialog (item 1 of argv) default answer "" '
    "with title (item 2 of argv) with hidden answer\n"
    "        return text returned of result\n"
    "    end tell\n"
    "end run"
)

_CONFIRM_DIALOG_SCRIPT = (
    "on run argv\n"
    '    tell application "System Events"\n'
    "        display dialog (item 1 of argv) with title (item 2 of argv) "
    'buttons {"Cancel", "OK"} default button "OK"\n'
    "        return button returned of result\n"
    "    end tell\n"
    "end run"
)


def _is_osascript_user_canceled(stderr: str) -> bool:
    """Return True when osascript stderr reports user cancellation (-128)."""
    lowered = stderr.lower()
    return any(marker in lowered for marker in OSASCRIPT_USER_CANCELED_MARKERS)


def _raise_if_osascript_failed(result: subprocess.CompletedProcess, kind: str) -> None:
    """Raise when a non-zero osascript exit was a failure, not a user decision.

    Args:
        result: The finished ``osascript`` process.
        kind: Dialog kind, used in the error message.

    Raises:
        DialogUnavailableError: stderr carries an AppleScript execution error
            other than user cancellation (-128), meaning no dialog was shown.
    """
    stderr = result.stderr or ""
    if _is_osascript_user_canceled(stderr):
        return
    if OSASCRIPT_ERROR_MARKER in stderr.lower():
        raise DialogUnavailableError(
            f"osascript could not show the {kind} dialog: {stderr.strip()}"
        )


class MacOSHandler(PlatformHandler):
    """macOS-specific functionality."""

    def setup(self) -> None:
        """Hide from Dock, show only in menu bar."""
        try:
            from AppKit import NSApplication, NSApplicationActivationPolicyAccessory

            NSApplication.sharedApplication().setActivationPolicy_(
                NSApplicationActivationPolicyAccessory
            )
        except ImportError:
            # AppKit not available, continue without Dock hiding
            pass

    def prompt_input(
        self, title: str, message: str, hidden: bool = False
    ) -> str | None:
        """Show native macOS input dialog.

        Args:
            title: Dialog title.
            message: Prompt message.
            hidden: When True, mask the entered text with ``with hidden answer``.

        Returns:
            User input string, or None if the user cancelled (or did not answer
            within the timeout).

        Raises:
            DialogUnavailableError: osascript is missing or reported an
                execution error, so no dialog ever reached the screen.
        """
        script = _PROMPT_INPUT_HIDDEN_SCRIPT if hidden else _PROMPT_INPUT_SCRIPT
        try:
            result = subprocess.run(
                ["osascript", "-e", script, "--", message, title],
                capture_output=True,
                text=True,
                timeout=60,  # 1 minute timeout for user input
                check=False,  # returncode is inspected directly below
            )
        except subprocess.TimeoutExpired:
            # The dialog WAS shown; the user just did not answer it.
            return None
        except Exception as e:
            raise DialogUnavailableError(f"could not run osascript: {e}") from e

        if result.returncode == 0:
            return result.stdout.strip()
        _raise_if_osascript_failed(result, "input")
        return None  # The user cancelled.

    def confirm_dialog(self, title: str, message: str) -> bool:
        """Show native macOS confirmation dialog.

        Args:
            title: Dialog title.
            message: Confirmation message.

        Returns:
            True if the user clicked OK, False if the user declined (or did not
            answer within the timeout).

        Raises:
            DialogUnavailableError: osascript is missing or reported an
                execution error, so the user was never asked.
        """
        try:
            result = subprocess.run(
                ["osascript", "-e", _CONFIRM_DIALOG_SCRIPT, "--", message, title],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,  # returncode is inspected directly below
            )
        except subprocess.TimeoutExpired:
            # The dialog WAS shown; the user just did not answer it.
            return False
        except Exception as e:
            raise DialogUnavailableError(f"could not run osascript: {e}") from e

        if result.returncode == 0:
            return "OK" in result.stdout
        _raise_if_osascript_failed(result, "confirmation")
        return False  # The user clicked Cancel.

    def open_settings_dialog(self, config: "TrayConfig") -> bool:
        """Open ``tray.json`` in the default text editor.

        Args:
            config: Current configuration.

        Returns:
            True if the editor accepted the file.
        """
        return run_opener(["open", "-t", str(config.ensure_file())])

    def open_training_dialog(self) -> None:
        """Open training dialog in browser."""
        webbrowser.open("http://localhost:8080/training/new")

    def setup_autostart(self, enabled: bool) -> bool:
        """Configure Launch Agent for auto-start.

        Args:
            enabled: Whether to enable or disable auto-start.

        Returns:
            True if successful.
        """
        plist_path = Path.home() / "Library/LaunchAgents/ai.openadapt.tray.plist"

        try:
            if enabled:
                program_args = self._find_program_arguments()
                if not program_args:
                    print("Could not find openadapt-tray executable")
                    return False

                plist_data = {
                    "Label": "ai.openadapt.tray",
                    "ProgramArguments": program_args,
                    "LimitLoadToSessionType": "Aqua",
                    "RunAtLoad": True,
                    "KeepAlive": False,
                }
                plist_bytes = plistlib.dumps(plist_data, fmt=plistlib.FMT_XML)
                plist_path.parent.mkdir(parents=True, exist_ok=True)
                self._write_private_file_atomic(plist_path, plist_bytes)
                subprocess.run(["launchctl", "load", str(plist_path)], check=True)
            else:
                if plist_path.exists():
                    # check=False on purpose: unloading an agent that was
                    # never loaded exits non-zero, and we still want to delete
                    # the plist below.
                    subprocess.run(
                        ["launchctl", "unload", str(plist_path)],
                        capture_output=True,
                        check=False,
                    )
                    plist_path.unlink()
            return True
        except Exception as e:
            print(f"Error configuring auto-start: {e}")
            return False

    @staticmethod
    def _write_private_file_atomic(path: Path, data: bytes) -> None:
        """Write ``data`` to ``path`` atomically with ``0o600`` permissions."""
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            # Windows has no os.fchmod; mkstemp already made the file private.
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        except Exception:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise

    def _find_program_arguments(self) -> list[str]:
        """Return the ``ProgramArguments`` list for the LaunchAgent plist."""
        exe = shutil.which("openadapt-tray")
        if exe:
            return [exe]
        return [sys.executable, "-m", "openadapt_tray"]

    def _find_executable(self) -> str | None:
        """Find the openadapt-tray executable path."""
        args = self._find_program_arguments()
        return " ".join(args) if args else None

    @property
    def supports_autostart(self) -> bool:
        """Check if auto-start configuration is supported."""
        return True

    def cleanup(self) -> None:
        """Cleanup any platform-specific resources."""
