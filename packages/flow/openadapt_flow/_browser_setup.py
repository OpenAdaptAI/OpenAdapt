"""Lazy, on-first-use provisioning of the Chromium browser Playwright needs.

The base runtime deliberately has no browser dependency. Native desktop, RDP,
and Citrix users therefore install neither Playwright's ~34-47 MB platform
wheel nor its separate Chromium runtime. Browser users select the ``browser``
extra once; the matching Chromium build is then provisioned lazily on the first
real browser launch.

Design constraints:

* **No import-time side effects.** Importing this module (or the package) never
  touches the network or the filesystem beyond normal Python import -- the
  provisioning only happens when a browser launch is actually attempted.
* **At most once per process.** A module-level guard means the (cheap) probe
  runs a single time; a second launch in the same process is a no-op.
* **Idempotent across processes.** ``playwright install chromium`` is itself
  idempotent, and the probe skips it entirely once the binary is present, so a
  second *run* finds it installed and pays nothing.
* **No wasted downloads on fresh Linux machines.** Before downloading on
  Linux, a cheap probe checks for the shared libraries Chromium needs; when
  any are missing, the exact remedy is printed and the launch aborts cleanly
  instead of downloading a browser that could not start anyway.
* **Opt-out for air-gapped / pre-provisioned environments.** Set
  ``OPENADAPT_FLOW_NO_AUTO_INSTALL=1`` to skip the auto-install; the original
  clear Playwright "Executable doesn't exist ... run playwright install" error
  is then allowed to surface.
"""

from __future__ import annotations

import ctypes.util
import importlib.util
import os
import re
import shlex
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from openadapt_flow._browser_readiness import (
    chromium_launch_args,
    require_rendering_ready,
)

#: Environment variable that disables the auto-install (air-gapped / CI that
#: pre-provisions the browser itself). Any non-empty value opts out.
NO_AUTO_INSTALL_ENV = "OPENADAPT_FLOW_NO_AUTO_INSTALL"

_NOTICE = "Downloading the Chromium browser OpenAdapt needs (first run only)…"

#: Shared-library soname bases Playwright's Chromium needs at launch time on
#: Linux. These mirror the packages ``playwright install-deps chromium``
#: installs (NSS, ATK, X11 helpers, audio, GBM, …). Names are the
#: ``ctypes.util.find_library`` form: no ``lib`` prefix, no version suffix.
_LINUX_CHROMIUM_SONAMES = (
    "nss3",
    "nspr4",
    "atk-1.0",
    "atk-bridge-2.0",
    "atspi",
    "cups",
    "drm",
    "xkbcommon",
    # Linux's ldconfig cache keeps these X11 names case-sensitive. Lowercase
    # probes return None even after Playwright installs the matching packages.
    "Xcomposite",
    "Xdamage",
    "Xfixes",
    "Xrandr",
    "gbm",
    "pango-1.0",
    "cairo",
    "asound",
    # Not Chromium's own: the Node.js inside Playwright's driver needs libatomic,
    # and the opencv-python wheel in the browser extra needs libGL. See
    # _runs_without for the builds that do not.
    "atomic",
    "GL",
)

#: The two libraries above that ``playwright install-deps`` does not install,
#: with their Debian/Ubuntu packages. Without libatomic that command cannot even
#: start, because it runs on the same driver.
_NOT_IN_INSTALL_DEPS = {"atomic": "libatomic1", "GL": "libgl1"}


class BrowserSupportMissing(RuntimeError):
    """The optional Playwright driver is absent for a browser operation."""


def browser_support_installed() -> bool:
    """Return whether the optional driver is importable, without importing it."""
    try:
        return importlib.util.find_spec("playwright.sync_api") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def require_browser_support() -> None:
    """Refuse a web operation with the one-command install path.

    The command names this engine package's own extra, for the Python that is
    running, because the refusal reaches people who installed openadapt-flow
    or openadapt-agent without the OpenAdapt launcher. The launcher's base
    install already includes browser support.
    """
    if not browser_support_installed():
        command = shlex.join(
            [sys.executable, "-m", "pip", "install", "openadapt-flow[browser]"]
        )
        raise BrowserSupportMissing(
            "Browser recording and replay are an optional capability. Install "
            "them once with:\n\n"
            f"    {command}\n\n"
            "If you installed the OpenAdapt launcher, "
            "python -m pip install 'openadapt[browser]' does the same.\n"
            "Native desktop, RDP, and Citrix workflows do not need this extra."
        )


# Guards so the probe runs at most once per process even under concurrent
# first-launch attempts from multiple threads.
_ensured = False
# Reentrant: ensure_bundled_chromium holds it while calling
# ensure_chromium_installed, which takes it too.
_lock = threading.RLock()


def _opted_out() -> bool:
    """True when the user asked us not to auto-install (env var set)."""
    return bool(os.environ.get(NO_AUTO_INSTALL_ENV))


#: The Debian/Ubuntu package names matching :data:`_LINUX_CHROMIUM_SONAMES`,
#: shown as the manual alternative to ``playwright install-deps``.
_LINUX_APT_PACKAGES = (
    "libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libatspi2.0-0 "
    "libcups2 libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 "
    "libxfixes3 libxrandr2 libgbm1 libpango-1.0-0 libcairo2 libasound2"
)


def _playwright_module_command(*args: str) -> str:
    """Return a copyable Playwright command for this exact Python environment."""
    return shlex.join([sys.executable, "-m", "playwright", *args])


def _runs_without(soname: str) -> bool:
    """Return whether the part that usually needs ``soname`` works without it.

    ``opencv-python-headless`` needs no libGL, and older Playwright drivers need
    no libatomic. Asked only about a library that was not found.
    """
    if soname == "GL":
        try:
            import cv2  # noqa: F401
        except ModuleNotFoundError:
            return True
        except ImportError:
            return False
        return True
    if soname == "atomic":
        try:
            from playwright._impl._driver import compute_driver_executable

            executable = compute_driver_executable()
            node = executable[0] if isinstance(executable, tuple) else executable
            result = subprocess.run(
                [str(node), "--version"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        except (ImportError, OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0
    return False


def _missing_chromium_system_libs() -> list[str]:
    """Return the shared libraries the browser lacks on this Linux machine.

    Uses ``ctypes.util.find_library`` (an ``ldconfig``-based lookup: cheap,
    offline, and no subprocess spawned by us when everything is there). Returns
    an empty list on non-Linux platforms, where Playwright ships everything
    Chromium needs.
    """
    if sys.platform != "linux":
        return []
    return [
        soname
        for soname in _LINUX_CHROMIUM_SONAMES
        if ctypes.util.find_library(soname) is None and not _runs_without(soname)
    ]


def _require_linux_system_libs() -> None:
    """Refuse to download Chromium when its system libraries cannot exist.

    Fresh Linux machines without the X11/audio/NSS stack used to download the
    whole browser and only then fail at launch. When libraries are missing,
    print the exact remedy FIRST and abort cleanly before any download.
    """
    missing = _missing_chromium_system_libs()
    if not missing:
        return
    libs = ", ".join(missing)
    packages = [p for soname, p in _NOT_IN_INSTALL_DEPS.items() if soname in missing]
    if packages:
        # First, because the Playwright command below may need them to start.
        raise RuntimeError(
            "The browser cannot run on this machine yet: required system "
            f"libraries are missing ({libs}).\n\n"
            "On Debian/Ubuntu, install them once:\n\n"
            f"    sudo apt-get install -y {' '.join(packages)}\n"
            + (
                f"    {_playwright_module_command('install-deps', 'chromium')}\n"
                if len(missing) > len(packages)
                else ""
            )
            + "\nOn another Linux, install the packages that contain these "
            "libraries.\n\n"
            "Then run your command again. Nothing was downloaded."
        )
    install_deps = _playwright_module_command("install-deps", "chromium")
    raise RuntimeError(
        "Chromium cannot launch on this machine yet: required system "
        f"libraries are missing ({libs}).\n\n"
        "Install them once with the same Python environment that runs "
        "OpenAdapt. Playwright requests administrator access if the system "
        "package manager needs it:\n\n"
        f"    {install_deps}\n\n"
        "or, on Debian/Ubuntu:\n\n"
        f"    sudo apt-get install -y {_LINUX_APT_PACKAGES}\n\n"
        "Then run your command again. Nothing was downloaded."
    )


def _chromium_present() -> bool:
    """Return whether Playwright's Chromium browser binary is installed.

    Ask Playwright's non-actuating CLI for the exact install locations and
    require each completion marker. Do not start ``sync_playwright()`` only to
    inspect ``chromium.executable_path``. Playwright 1.62 can leave its driver
    connection task pending when that short-lived probe exits, which prints a
    false-success-shaped ``TargetClosedError`` after an otherwise healthy CLI
    command on Linux, macOS, and Windows.

    Any failure to determine the locations is treated as "not present" so the
    idempotent install is attempted rather than wrongly skipped.
    """
    require_browser_support()
    result = subprocess.run(
        [sys.executable, "-m", "playwright", "install", "--dry-run", "chromium"],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
    )
    locations = [
        Path(match.group(1).strip())
        for match in re.finditer(
            r"(?m)^\s*Install location:\s*(.+?)\s*$", result.stdout
        )
    ]
    return bool(locations) and all(
        (location / "INSTALLATION_COMPLETE").is_file() for location in locations
    )


def _install_chromium() -> None:
    """Run ``python -m playwright install chromium`` once, with a notice.

    On Linux, verifies first that Chromium's shared libraries are present and
    aborts with the exact remedy when they are not, so no download is wasted
    on a browser that could not launch.

    Raises:
        RuntimeError: if system libraries are missing (Linux), or if the
            install subprocess fails (e.g. offline or behind a proxy that
            blocks the Playwright CDN), with an actionable message pointing
            at the manual command, the proxy variable, and the opt-out.
    """
    require_browser_support()
    _require_linux_system_libs()
    print(_NOTICE, file=sys.stderr, flush=True)
    try:
        subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            check=True,
        )
    except (subprocess.CalledProcessError, OSError) as exc:
        install_browser = _playwright_module_command("install", "chromium")
        raise RuntimeError(
            "openadapt-flow could not automatically download the Chromium "
            "browser it needs. To install it manually, run:\n\n"
            f"    {install_browser}\n\n"
            "If you are behind a corporate proxy or firewall that blocks the "
            "Playwright download CDN, set HTTPS_PROXY first "
            "(for example: export HTTPS_PROXY=http://proxy.example.com:8080) "
            "and retry. If you are fully offline, install the browser on a "
            "connected machine and copy Playwright's cache directory "
            "(~/.cache/ms-playwright), or provision it another way. You can "
            f"also set {NO_AUTO_INSTALL_ENV}=1 to disable auto-install "
            "entirely."
        ) from exc


def ensure_chromium_installed() -> None:
    """Ensure Playwright's Chromium browser is available before a launch.

    Call this immediately before launching Chromium. It is safe to call from
    every browser-launch chokepoint: the work happens at most once per process
    (subsequent calls return immediately) and is a cheap no-op when the browser
    is already installed.

    When the browser is missing it verifies Chromium's system libraries
    (Linux), then downloads it once via ``playwright install chromium`` and
    prints a one-time notice. When :data:`NO_AUTO_INSTALL_ENV` is set it does
    nothing, leaving Playwright's own "browser not installed" error to surface
    at launch.
    """
    global _ensured
    require_browser_support()
    if _ensured:
        return
    with _lock:
        if _ensured:
            return
        if _opted_out():
            _ensured = True
            return
        try:
            present = _chromium_present()
        except Exception:
            # Could not determine presence (unexpected Playwright state); fall
            # back to the idempotent install rather than block the launch.
            present = False
        if not present:
            _install_chromium()
        _ensured = True


# ---------------------------------------------------------------------------
# Browser selection: the installed Chrome or Edge first, a download last.
# ---------------------------------------------------------------------------

#: Choose the browser: ``auto`` (default), ``chrome``, ``msedge``, or
#: ``bundled`` (always Playwright's own build, downloading it when missing).
BROWSER_ENV = "OPENADAPT_FLOW_BROWSER"

_INSTALLED_BROWSER_PATHS: dict[str, dict[str, tuple[str, ...]]] = {
    "chrome": {
        "darwin": ("/Applications/Google Chrome.app",),
        "linux": ("/opt/google/chrome/chrome",),
        "win32": (
            r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe",
            r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe",
            r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
        ),
    },
    "msedge": {
        "darwin": ("/Applications/Microsoft Edge.app",),
        "linux": ("/opt/microsoft/msedge/msedge",),
        "win32": (
            r"%PROGRAMFILES(X86)%\Microsoft\Edge\Application\msedge.exe",
            r"%PROGRAMFILES%\Microsoft\Edge\Application\msedge.exe",
        ),
    },
}


def installed_browser_channel() -> str | None:
    """Return the Playwright channel of an installed Chrome or Edge, or None.

    Checks the vendors' standard install paths only: no subprocess and no
    network. Playwright resolves the same paths when it launches a channel.
    """
    platform = "win32" if sys.platform.startswith("win") else sys.platform
    for channel, by_platform in _INSTALLED_BROWSER_PATHS.items():
        for raw in by_platform.get(platform, ()):
            if Path(os.path.expandvars(raw)).exists():
                return channel
    return None


def _bundled_present(*, only_shell: bool) -> bool:
    """Return whether Playwright's own build is installed (see _chromium_present)."""
    if not only_shell:
        return _chromium_present()
    require_browser_support()
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "playwright",
            "install",
            "--dry-run",
            "--only-shell",
            "chromium",
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
    )
    locations = [
        Path(match.group(1).strip())
        for match in re.finditer(
            r"(?m)^\s*Install location:\s*(.+?)\s*$", result.stdout
        )
        if "headless_shell" in match.group(1)
    ]
    return bool(locations) and all(
        (location / "INSTALLATION_COMPLETE").is_file() for location in locations
    )


def _install_headless_shell() -> None:
    """Download only Chromium's headless shell (about a fifth of the full build)."""
    require_browser_support()
    _require_linux_system_libs()
    print(
        "openadapt-flow: no Chrome or Edge found, so downloading Playwright's "
        "headless Chromium once (about 90 MB). Later runs reuse it.",
        file=sys.stderr,
        flush=True,
    )
    try:
        subprocess.run(
            [sys.executable, "-m", "playwright", "install", "--only-shell", "chromium"],
            check=True,
        )
    except (subprocess.CalledProcessError, OSError) as exc:
        raise RuntimeError(
            "openadapt-flow could not download the headless Chromium it needs. "
            "Install Google Chrome or Microsoft Edge, or run:\n\n"
            f"    {_playwright_module_command('install', '--only-shell', 'chromium')}"
            f"\n\nSet {NO_AUTO_INSTALL_ENV}=1 to disable auto-install."
        ) from exc


_bundled_ready: set[bool] = set()


def ensure_bundled_chromium(*, headless: bool) -> None:
    """Make Playwright's own Chromium available, downloading the smallest build.

    Headless launches need only the headless shell. Headed launches need the
    full browser.
    """
    if _opted_out() or headless in _bundled_ready:
        return
    with _lock:
        if headless in _bundled_ready:
            return
        if headless:
            try:
                present = _bundled_present(only_shell=True)
            except Exception:
                present = False
            if not present:
                _install_headless_shell()
        else:
            ensure_chromium_installed()
        _bundled_ready.add(headless)


def chromium_launch_options(*, headless: bool) -> dict[str, str | list[str]]:
    """Return the extra ``chromium.launch`` options for this machine.

    Default order: an installed Chrome, then an installed Edge, then
    Playwright's own build (downloaded once when missing). The bundled
    options omit ``channel`` and include the same keychain flags.
    """
    require_browser_support()
    options: dict[str, str | list[str]] = {"args": chromium_launch_args()}
    choice = (os.environ.get(BROWSER_ENV) or "auto").strip().lower()
    if choice in ("chrome", "msedge"):
        return {**options, "channel": choice}
    if choice == "auto":
        channel = installed_browser_channel()
        if channel is not None:
            return {**options, "channel": channel}
    elif choice != "bundled":
        raise RuntimeError(
            f"{BROWSER_ENV}={choice!r} is not one of auto, chrome, msedge, bundled"
        )
    ensure_bundled_chromium(headless=headless)
    return options


def launch_chromium(chromium: Any, *, headless: bool) -> Any:
    """Launch the selected browser; fall back to Playwright's own on failure.

    A channel browser that is present but does not start (a broken install, a
    managed-policy block) must not end the run, so the bundled build is the
    fallback for ``auto``.
    """
    options = chromium_launch_options(headless=headless)
    try:
        browser = chromium.launch(headless=headless, **options)
    except Exception as exc:
        if (
            "channel" not in options
            or (os.environ.get(BROWSER_ENV) or "auto").strip().lower() != "auto"
        ):
            raise
        channel = options.pop("channel")
        print(
            f"openadapt-flow: {channel} did not start ({exc}); "
            "using Playwright's own Chromium instead.",
            file=sys.stderr,
            flush=True,
        )
        ensure_bundled_chromium(headless=headless)
        browser = chromium.launch(headless=headless, **options)
    # Readiness failure is not a launch error and never triggers a fallback.
    require_rendering_ready(browser)
    return browser
