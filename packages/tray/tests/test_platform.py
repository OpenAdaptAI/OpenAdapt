"""Tests for platform detection and handlers."""

import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

from openadapt_tray.platform import get_platform_handler
from openadapt_tray.platform.base import DialogUnavailableError, PlatformHandler
from openadapt_tray.platform.linux import LinuxHandler
from openadapt_tray.platform.macos import MacOSHandler
from openadapt_tray.platform.windows import WindowsHandler


class TestPlatformDetection:
    """Tests for platform detection."""

    @patch("sys.platform", "darwin")
    def test_macos_detection(self):
        """Test that macOS platform is detected."""
        from openadapt_tray.platform.macos import MacOSHandler

        handler = get_platform_handler()
        assert isinstance(handler, MacOSHandler)

    @patch("sys.platform", "win32")
    def test_windows_detection(self):
        """Test that Windows platform is detected."""
        from openadapt_tray.platform.windows import WindowsHandler

        handler = get_platform_handler()
        assert isinstance(handler, WindowsHandler)

    @patch("sys.platform", "linux")
    def test_linux_detection(self):
        """Test that Linux platform is detected."""
        from openadapt_tray.platform.linux import LinuxHandler

        handler = get_platform_handler()
        assert isinstance(handler, LinuxHandler)


class TestPlatformHandlerBase:
    """Tests for PlatformHandler base class behavior."""

    def test_base_class_is_abstract(self):
        """Test that PlatformHandler cannot be instantiated directly."""
        with pytest.raises(TypeError):
            PlatformHandler()

    def test_supports_native_dialogs_default(self):
        """Test default value for supports_native_dialogs."""

        class TestHandler(PlatformHandler):
            def setup(self):
                pass

            def prompt_input(self, title, message):
                return None

            def confirm_dialog(self, title, message):
                return False

            def open_settings_dialog(self, config):
                pass

            def open_training_dialog(self):
                pass

        handler = TestHandler()
        assert handler.supports_native_dialogs is True

    def test_supports_autostart_default(self):
        """Test default value for supports_autostart."""

        class TestHandler(PlatformHandler):
            def setup(self):
                pass

            def prompt_input(self, title, message):
                return None

            def confirm_dialog(self, title, message):
                return False

            def open_settings_dialog(self, config):
                pass

            def open_training_dialog(self):
                pass

        handler = TestHandler()
        assert handler.supports_autostart is False

    def test_setup_autostart_returns_false_by_default(self):
        """Test default setup_autostart returns False."""

        class TestHandler(PlatformHandler):
            def setup(self):
                pass

            def prompt_input(self, title, message):
                return None

            def confirm_dialog(self, title, message):
                return False

            def open_settings_dialog(self, config):
                pass

            def open_training_dialog(self):
                pass

        handler = TestHandler()
        assert handler.setup_autostart(True) is False


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
class TestMacOSHandler:
    """Tests for macOS-specific handler."""

    def test_setup_hides_dock(self):
        """Test that setup attempts to hide from Dock."""
        from openadapt_tray.platform.macos import MacOSHandler

        handler = MacOSHandler()
        # Should not raise even if AppKit not available
        handler.setup()

    @patch("subprocess.run")
    def test_prompt_input_calls_osascript(self, mock_run):
        """Test that prompt_input uses osascript."""
        from openadapt_tray.platform.macos import MacOSHandler

        mock_run.return_value = MagicMock(returncode=0, stdout="test input\n")

        handler = MacOSHandler()
        result = handler.prompt_input("Title", "Message")

        assert result == "test input"
        mock_run.assert_called_once()
        args = mock_run.call_args[0][0]
        assert args[0] == "osascript"

    @patch("subprocess.run")
    def test_confirm_dialog_returns_true_on_ok(self, mock_run):
        """Test that confirm_dialog returns True when OK clicked."""
        from openadapt_tray.platform.macos import MacOSHandler

        mock_run.return_value = MagicMock(returncode=0, stdout="OK\n")

        handler = MacOSHandler()
        result = handler.confirm_dialog("Title", "Message")

        assert result is True

    @patch("subprocess.run")
    def test_confirm_dialog_returns_false_on_cancel(self, mock_run):
        """Test that confirm_dialog returns False when cancelled."""
        from openadapt_tray.platform.macos import MacOSHandler

        mock_run.return_value = MagicMock(returncode=1, stdout="")

        handler = MacOSHandler()
        result = handler.confirm_dialog("Title", "Message")

        assert result is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
class TestWindowsHandler:
    """Tests for Windows-specific handler."""

    def test_setup_does_nothing(self):
        """Test that Windows setup completes without error."""
        from openadapt_tray.platform.windows import WindowsHandler

        handler = WindowsHandler()
        handler.setup()  # Should not raise


@pytest.mark.skipif(sys.platform != "linux", reason="Linux only")
class TestLinuxHandler:
    """Tests for Linux-specific handler."""

    def test_setup_does_nothing(self):
        """Test that Linux setup completes without error."""
        from openadapt_tray.platform.linux import LinuxHandler

        handler = LinuxHandler()
        handler.setup()  # Should not raise


class TestLinuxDialogsSeparateFailureFromAnswer:
    """A dialog tool that could not run must not speak for the user.

    zenity/kdialog exit 1 when the user cancels and 255 when the tool itself
    fails (no DISPLAY, broken GTK). Treating every non-zero exit as the user's
    answer both invented an answer AND skipped the remaining fallbacks.
    """

    def _result(self, returncode, stdout=""):
        return subprocess.CompletedProcess([], returncode, stdout, "")

    def test_prompt_input_exit_1_is_a_real_cancel(self):
        handler = LinuxHandler()
        with patch("subprocess.run", return_value=self._result(1)) as run:
            assert handler.prompt_input("t", "m") is None
        # Cancel is an answer: no point asking kdialog the same question.
        assert run.call_count == 1

    def test_prompt_input_tool_failure_tries_the_next_tool(self):
        handler = LinuxHandler()
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd[0])
            if cmd[0] == "zenity":
                return self._result(255)  # zenity could not show anything
            return self._result(0, "typed name")

        with patch("subprocess.run", side_effect=fake_run):
            assert handler.prompt_input("t", "m") == "typed name"
        assert calls == ["zenity", "kdialog"]

    def test_prompt_input_raises_when_nothing_can_ask(self):
        handler = LinuxHandler()
        with (
            patch("subprocess.run", return_value=self._result(255)),
            patch.dict(sys.modules, {"tkinter": None}),
            pytest.raises(DialogUnavailableError),
        ):
            handler.prompt_input("t", "m")

    def test_confirm_dialog_exit_1_is_a_real_no(self):
        handler = LinuxHandler()
        with patch("subprocess.run", return_value=self._result(1)) as run:
            assert handler.confirm_dialog("t", "m") is False
        assert run.call_count == 1

    def test_confirm_dialog_tool_failure_tries_the_next_tool(self):
        handler = LinuxHandler()
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd[0])
            if cmd[0] == "zenity":
                return self._result(255)
            return self._result(0)

        with patch("subprocess.run", side_effect=fake_run):
            assert handler.confirm_dialog("t", "m") is True
        assert calls == ["zenity", "kdialog"]

    def test_confirm_dialog_raises_rather_than_answering_no_for_the_user(self):
        handler = LinuxHandler()
        with (
            patch("subprocess.run", return_value=self._result(255)),
            patch.dict(sys.modules, {"tkinter": None}),
            pytest.raises(DialogUnavailableError),
        ):
            handler.confirm_dialog("t", "m")


class TestWindowsDialogsSeparateFailureFromAnswer:
    def test_confirm_dialog_raises_when_no_dialog_can_be_shown(self):
        handler = WindowsHandler()
        # Block BOTH mechanisms, on every OS: blocking ctypes matters on
        # Windows runners, where the real MessageBoxW would block forever.
        with (
            patch.dict(sys.modules, {"ctypes": None, "tkinter": None}),
            pytest.raises(DialogUnavailableError),
        ):
            handler.confirm_dialog("t", "m")

    def test_prompt_input_raises_when_no_dialog_can_be_shown(self):
        handler = WindowsHandler()
        with (
            patch.dict(sys.modules, {"tkinter": None}),
            pytest.raises(DialogUnavailableError),
        ):
            handler.prompt_input("t", "m")


class TestMacOSDialogsSeparateFailureFromAnswer:
    """osascript exits 1 for a user cancel AND for an execution error."""

    def _result(self, returncode, stdout="", stderr=""):
        return subprocess.CompletedProcess([], returncode, stdout, stderr)

    def test_cancel_is_an_answer(self):
        handler = MacOSHandler()
        with patch("subprocess.run", return_value=self._result(1, "", "")):
            assert handler.confirm_dialog("t", "m") is False
            assert handler.prompt_input("t", "m") is None

    def test_execution_error_raises_instead_of_answering_for_the_user(self):
        handler = MacOSHandler()
        failure = self._result(
            1, "", "execution error: Not authorized to send Apple events (-1743)"
        )
        with patch("subprocess.run", return_value=failure):
            with pytest.raises(DialogUnavailableError):
                handler.confirm_dialog("t", "m")
            with pytest.raises(DialogUnavailableError):
                handler.prompt_input("t", "m")

    def test_missing_osascript_raises(self):
        handler = MacOSHandler()
        with patch("subprocess.run", side_effect=FileNotFoundError("osascript")):
            with pytest.raises(DialogUnavailableError):
                handler.confirm_dialog("t", "m")
            with pytest.raises(DialogUnavailableError):
                handler.prompt_input("t", "m")

    def test_ok_is_still_ok(self):
        handler = MacOSHandler()
        with patch("subprocess.run", return_value=self._result(0, "OK", "")):
            assert handler.confirm_dialog("t", "m") is True


class TestSettingsOpensTrayJson:
    """Settings opens tray.json; it used to open a dead localhost:8080 page."""

    def _config(self, tmp_path):
        from openadapt_tray.config import TrayConfig

        config = TrayConfig()
        path = tmp_path / "tray.json"
        return config, path

    @pytest.mark.parametrize(
        ("handler_class", "command"),
        [(MacOSHandler, ["open", "-t"]), (LinuxHandler, ["xdg-open"])],
    )
    def test_opens_the_file_and_reports_success(self, tmp_path, handler_class, command):
        from openadapt_tray.config import TrayConfig

        config, path = self._config(tmp_path)
        with (
            patch.object(TrayConfig, "config_path", return_value=path),
            patch(
                "openadapt_tray.platform.base.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, b"", b""),
            ) as run,
        ):
            assert handler_class().open_settings_dialog(config) is True
        assert run.call_args.args[0] == [*command, str(path)]
        assert path.exists()

    def test_windows_starts_notepad_without_waiting(self, tmp_path):
        from openadapt_tray.config import TrayConfig

        config, path = self._config(tmp_path)
        with (
            patch.object(TrayConfig, "config_path", return_value=path),
            patch("openadapt_tray.platform.windows.subprocess.Popen") as popen,
        ):
            assert WindowsHandler().open_settings_dialog(config) is True
        assert popen.call_args.args[0] == ["notepad.exe", str(path)]

    def test_windows_missing_notepad_reports_failure(self, tmp_path):
        from openadapt_tray.config import TrayConfig

        config, path = self._config(tmp_path)
        with (
            patch.object(TrayConfig, "config_path", return_value=path),
            patch(
                "openadapt_tray.platform.windows.subprocess.Popen",
                side_effect=FileNotFoundError,
            ),
        ):
            assert WindowsHandler().open_settings_dialog(config) is False

    def test_failed_opener_reports_failure(self, tmp_path):
        from openadapt_tray.config import TrayConfig

        config, path = self._config(tmp_path)
        with (
            patch.object(TrayConfig, "config_path", return_value=path),
            patch(
                "openadapt_tray.platform.base.subprocess.run",
                return_value=subprocess.CompletedProcess([], 1, b"", b"no editor"),
            ),
        ):
            assert LinuxHandler().open_settings_dialog(config) is False

    def test_missing_opener_reports_failure(self, tmp_path):
        from openadapt_tray.config import TrayConfig

        config, path = self._config(tmp_path)
        with (
            patch.object(TrayConfig, "config_path", return_value=path),
            patch(
                "openadapt_tray.platform.base.subprocess.run",
                side_effect=FileNotFoundError,
            ),
        ):
            assert LinuxHandler().open_settings_dialog(config) is False


class TestMacOSAppleScriptSecurityAndCancel:
    """Verify argv-only AppleScript invocation, -128 cancel, hidden input, and plist."""

    PAYLOADS = (
        'foo" & (do shell script "id") & "',
        'back\\slash\\"quote',
        "line1\nline2\r\nline3",
        "unicode — café 日本語 🔐",
    )

    @pytest.mark.parametrize("payload", PAYLOADS)
    def test_prompt_input_passes_payload_via_argv_never_interpolated(self, payload):
        handler = MacOSHandler()
        ok = subprocess.CompletedProcess([], 0, "answer\n", "")
        with patch("subprocess.run", return_value=ok) as run:
            assert handler.prompt_input(payload, payload) == "answer"

        cmd = run.call_args.args[0]
        assert cmd[0:2] == ["osascript", "-e"]
        script = cmd[2]
        assert "on run argv" in script
        assert "item 1 of argv" in script
        assert "item 2 of argv" in script
        assert payload not in script
        assert cmd[3:] == ["--", payload, payload]

    @pytest.mark.parametrize("payload", PAYLOADS)
    def test_confirm_dialog_passes_payload_via_argv_never_interpolated(self, payload):
        handler = MacOSHandler()
        ok = subprocess.CompletedProcess([], 0, "OK\n", "")
        with patch("subprocess.run", return_value=ok) as run:
            assert handler.confirm_dialog(payload, payload) is True

        cmd = run.call_args.args[0]
        assert cmd[0:2] == ["osascript", "-e"]
        script = cmd[2]
        assert "on run argv" in script
        assert payload not in script
        assert cmd[3:] == ["--", payload, payload]

    def test_user_canceled_128_is_not_dialog_unavailable(self):
        handler = MacOSHandler()
        canceled = subprocess.CompletedProcess(
            [], 1, "", "execution error: User canceled. (-128)\n"
        )
        with patch("subprocess.run", return_value=canceled):
            assert handler.prompt_input("Title", "Message") is None
            assert handler.confirm_dialog("Title", "Message") is False

    def test_macos_hidden_prompt_uses_hidden_answer(self):
        handler = MacOSHandler()
        ok = subprocess.CompletedProcess([], 0, "s3cr3t\n", "")
        with patch("subprocess.run", return_value=ok) as run:
            assert (
                handler.prompt_input("API Key", "Enter token:", hidden=True) == "s3cr3t"
            )

        cmd = run.call_args.args[0]
        assert "with hidden answer" in cmd[2]
        assert cmd[3:] == ["--", "Enter token:", "API Key"]

    def test_macos_launch_agent_plist_uses_list_program_arguments_and_0600(
        self, tmp_path, monkeypatch
    ):
        import plistlib
        import stat

        monkeypatch.setattr("openadapt_tray.platform.macos.Path.home", lambda: tmp_path)
        handler = MacOSHandler()
        with (
            patch("openadapt_tray.platform.macos.shutil.which", return_value=None),
            patch("subprocess.run") as run,
        ):
            assert handler.setup_autostart(True) is True

        plist_path = tmp_path / "Library/LaunchAgents/ai.openadapt.tray.plist"
        assert plist_path.exists()
        # NTFS does not report POSIX 0o600.
        if os.name != "nt":
            assert stat.S_IMODE(plist_path.stat().st_mode) == 0o600

        parsed = plistlib.loads(plist_path.read_bytes())
        assert parsed["Label"] == "ai.openadapt.tray"
        assert parsed["ProgramArguments"] == [sys.executable, "-m", "openadapt_tray"]
        assert parsed["LimitLoadToSessionType"] == "Aqua"
        assert parsed["RunAtLoad"] is True
        assert parsed["KeepAlive"] is False
        run.assert_called_once_with(["launchctl", "load", str(plist_path)], check=True)

    def test_private_file_write_works_without_fchmod(self, tmp_path, monkeypatch):
        """Windows has no os.fchmod, and pull requests run only on Linux."""
        monkeypatch.delattr(os, "fchmod", raising=False)
        path = tmp_path / "agent.plist"
        MacOSHandler._write_private_file_atomic(path, b"data")

        assert path.read_bytes() == b"data"
        assert list(tmp_path.iterdir()) == [path]
        if os.name != "nt":
            assert path.stat().st_mode & 0o777 == 0o600


class TestHiddenSecretPromptCrossPlatform:
    """Verify hidden=True secret entry on Windows and Linux handlers."""

    def test_windows_hidden_prompt_masks_with_asterisk(self):
        import types

        fake_tk = types.ModuleType("tkinter")
        fake_root = MagicMock()
        fake_tk.Tk = MagicMock(return_value=fake_root)
        fake_simpledialog = types.ModuleType("tkinter.simpledialog")
        fake_simpledialog.askstring = MagicMock(return_value="secret-val")
        fake_tk.simpledialog = fake_simpledialog

        handler = WindowsHandler()
        with patch.dict(
            sys.modules,
            {"tkinter": fake_tk, "tkinter.simpledialog": fake_simpledialog},
        ):
            result = handler.prompt_input("Token", "Enter token:", hidden=True)

        assert result == "secret-val"
        fake_simpledialog.askstring.assert_called_once_with(
            "Token", "Enter token:", parent=fake_root, show="*"
        )

    def test_linux_hidden_prompt_uses_zenity_password(self):
        handler = LinuxHandler()
        ok = subprocess.CompletedProcess([], 0, "secret-val\n", "")
        with patch("subprocess.run", return_value=ok) as run:
            assert (
                handler.prompt_input("Token", "Enter token:", hidden=True)
                == "secret-val"
            )

        cmd = run.call_args.args[0]
        assert cmd == ["zenity", "--password", "--title=Token"]

    def test_linux_hidden_prompt_falls_back_to_kdialog_password(self):
        handler = LinuxHandler()
        seen = []

        def fake_run(cmd, **kwargs):
            seen.append(cmd)
            if cmd[0] == "zenity":
                raise FileNotFoundError("zenity")
            return subprocess.CompletedProcess([], 0, "secret-val\n", "")

        with patch("subprocess.run", side_effect=fake_run):
            assert (
                handler.prompt_input("Token", "Enter token:", hidden=True)
                == "secret-val"
            )

        assert seen[-1] == ["kdialog", "--password", "Enter token:", "--title", "Token"]
