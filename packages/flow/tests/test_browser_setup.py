"""Unit tests for lazy Chromium auto-provisioning (`_browser_setup`).

These verify the developer-experience contract without ever downloading a
browser: the install subprocess is always mocked. Covered:

* no-op when the browser is already present (subprocess NOT called),
* installs exactly once when the browser is missing (subprocess called once,
  even across repeated calls),
* the ``OPENADAPT_FLOW_NO_AUTO_INSTALL`` opt-out skips the install entirely,
* a failing install surfaces an actionable error,
* importing the package triggers no install (import stays side-effect-free),
* on Linux, missing Chromium system libraries abort BEFORE any download with
  the exact remedy (probes are monkeypatched; no network, no host state).
"""

from __future__ import annotations

import builtins
import importlib
import subprocess
from pathlib import Path

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 compatibility
    import tomli as tomllib

import openadapt_flow._browser_setup as bs


def test_playwright_is_browser_extra_not_base_dependency():
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())[
        "project"
    ]
    assert not any(item.startswith("playwright") for item in project["dependencies"])
    # Since 3.0.0 the browser extra also carries the vision extra, so it
    # installs what it did when the vision stack was a base dependency.
    assert project["optional-dependencies"]["browser"] == [
        "openadapt-flow[vision]",
        "playwright>=1.44",
    ]


@pytest.fixture(autouse=True)
def _reset_guard(monkeypatch):
    """Reset the once-per-process guard and clear the opt-out env var so each
    test starts from a clean slate."""
    monkeypatch.setattr(bs, "_ensured", False)
    monkeypatch.delenv(bs.NO_AUTO_INSTALL_ENV, raising=False)
    yield


def test_noop_when_browser_present(monkeypatch):
    """Present browser -> probe returns True -> install NEVER runs."""
    monkeypatch.setattr(bs, "_chromium_present", lambda: True)
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append((a, k)))

    bs.ensure_chromium_installed()

    assert calls == []


def test_presence_probe_uses_non_actuating_cli_and_completion_markers(
    monkeypatch, tmp_path
):
    """The readiness probe must not start a Playwright driver connection."""
    chromium = tmp_path / "chromium-1234"
    ffmpeg = tmp_path / "ffmpeg-1011"
    shell = tmp_path / "chromium_headless_shell-1234"
    for location in (chromium, ffmpeg, shell):
        location.mkdir()
        (location / "INSTALLATION_COMPLETE").write_text("", encoding="utf-8")

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=(
                f"Install location: {chromium}\n"
                f"  Install location:    {ffmpeg}\n"
                f"Install location: {shell}\n"
            ),
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert bs._chromium_present() is True
    assert calls[0][0][1:] == [
        "-m",
        "playwright",
        "install",
        "--dry-run",
        "chromium",
    ]
    assert calls[0][1]["stdout"] is subprocess.PIPE
    assert calls[0][1]["stderr"] is subprocess.STDOUT


def test_presence_probe_refuses_a_partial_install(monkeypatch, tmp_path):
    chromium = tmp_path / "chromium-1234"
    chromium.mkdir()

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            cmd, 0, stdout=f"Install location: {chromium}\n"
        ),
    )

    assert bs._chromium_present() is False


def test_missing_browser_extra_refuses_before_network_or_subprocess(monkeypatch):
    """A non-browser base install gets one exact install action, not an import trace."""
    monkeypatch.setattr(bs, "browser_support_installed", lambda: False)
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append((a, k)))

    with pytest.raises(bs.BrowserSupportMissing) as exc:
        bs.ensure_chromium_installed()

    message = str(exc.value)
    install_lines = [line for line in message.splitlines() if "pip install" in line]
    # The command names the extra on the engine package that raised this, so
    # an openadapt-flow or openadapt-agent install isn't sent to the launcher.
    assert "openadapt-flow[browser]" in install_lines[0]
    assert "openadapt[browser]" in message  # the launcher equivalent
    assert "RDP" in message
    assert calls == []


def test_demo_record_without_browser_extra_names_the_engine_extra(
    monkeypatch, tmp_path, capsys
):
    """The CLI refusal an agent-only install sees names openadapt-flow[browser]."""
    from openadapt_flow.__main__ import main

    monkeypatch.setattr(bs, "browser_support_installed", lambda: False)
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: pytest.fail("no subprocess expected")
    )

    rc = main(["demo-record", "--out", str(tmp_path / "rec")])

    assert rc == 2
    err = capsys.readouterr().err
    assert "Browser setup required" in err
    assert "openadapt-flow[browser]" in err


def test_installs_once_when_missing(monkeypatch):
    """Missing browser -> install runs exactly once, even on repeat calls."""
    monkeypatch.setattr(bs, "_chromium_present", lambda: False)
    monkeypatch.setattr(bs, "_missing_chromium_system_libs", lambda: [])
    calls = []

    def fake_run(cmd, *a, **k):
        calls.append(cmd)

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr(subprocess, "run", fake_run)

    bs.ensure_chromium_installed()
    bs.ensure_chromium_installed()  # second call is a no-op (guarded)
    bs.ensure_chromium_installed()

    assert len(calls) == 1
    cmd = calls[0]
    assert cmd[1:] == ["-m", "playwright", "install", "chromium"]


def test_opt_out_skips_install(monkeypatch):
    """OPENADAPT_FLOW_NO_AUTO_INSTALL set -> neither probe nor install runs."""
    monkeypatch.setenv(bs.NO_AUTO_INSTALL_ENV, "1")

    def _boom():
        raise AssertionError("probe must not run when opted out")

    monkeypatch.setattr(bs, "_chromium_present", _boom)
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append((a, k)))

    bs.ensure_chromium_installed()

    assert calls == []


def test_failed_install_raises_actionable_error(monkeypatch):
    """A failing install subprocess surfaces a clear, actionable RuntimeError."""
    monkeypatch.setattr(bs, "_chromium_present", lambda: False)
    monkeypatch.setattr(bs, "_missing_chromium_system_libs", lambda: [])

    def fake_run(cmd, *a, **k):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError) as exc:
        bs.ensure_chromium_installed()

    msg = str(exc.value)
    assert "playwright install chromium" in msg
    assert bs.NO_AUTO_INSTALL_ENV in msg
    # Proxy guidance for CDN-blocked / offline machines.
    assert "HTTPS_PROXY" in msg


def test_probe_failure_falls_back_to_install(monkeypatch):
    """If the probe raises (unexpected Playwright state), install still runs."""

    def _raise():
        raise RuntimeError("driver blew up")

    monkeypatch.setattr(bs, "_chromium_present", _raise)
    monkeypatch.setattr(bs, "_missing_chromium_system_libs", lambda: [])
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k: calls.append(cmd))

    bs.ensure_chromium_installed()

    assert len(calls) == 1


def test_import_is_side_effect_free(monkeypatch):
    """Importing the package must NOT trigger an install (no import-time work)."""
    called = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: called.append((a, k)))

    importlib.reload(importlib.import_module("openadapt_flow"))

    assert called == []


# --- Linux shared-library gate ---------------------------------------------


def test_lib_probe_is_empty_off_linux(monkeypatch):
    """Non-Linux platforms never report missing libraries."""
    monkeypatch.setattr(bs.sys, "platform", "darwin")

    def _boom(name):
        raise AssertionError("find_library must not run off Linux")

    monkeypatch.setattr(bs.ctypes.util, "find_library", _boom)

    assert bs._missing_chromium_system_libs() == []


def test_lib_probe_reports_only_missing_sonames(monkeypatch):
    """On Linux, exactly the sonames find_library cannot resolve are listed."""
    monkeypatch.setattr(bs.sys, "platform", "linux")
    present = {"nss3", "gbm"}

    def fake_find_library(name):
        return "lib{}.so.9".format(name) if name in present else None

    monkeypatch.setattr(bs.ctypes.util, "find_library", fake_find_library)
    monkeypatch.setattr(bs, "_runs_without", lambda soname: False)

    missing = bs._missing_chromium_system_libs()

    assert set(missing) == set(bs._LINUX_CHROMIUM_SONAMES) - present
    # Deterministic order for stable error messages.
    assert missing == [s for s in bs._LINUX_CHROMIUM_SONAMES if s not in present]


def test_x11_production_probes_preserve_linux_name_case(monkeypatch):
    """The production probe must pass the exact case-sensitive X11 names."""
    monkeypatch.setattr(bs.sys, "platform", "linux")
    calls = []

    def fake_find_library(name):
        calls.append(name)
        return f"lib{name}.so"

    monkeypatch.setattr(bs.ctypes.util, "find_library", fake_find_library)

    assert bs._missing_chromium_system_libs() == []
    for soname in ("Xcomposite", "Xdamage", "Xfixes", "Xrandr"):
        assert soname in calls
        assert soname.lower() not in calls


@pytest.mark.skipif(bs.sys.platform != "linux", reason="Linux ldconfig only")
@pytest.mark.parametrize(
    "soname",
    ("Xcomposite", "Xdamage", "Xfixes", "Xrandr"),
)
def test_x11_probe_resolves_real_playwright_library(soname):
    """The exact case-sensitive probes resolve Playwright's installed X11 libs."""
    assert bs.ctypes.util.find_library(soname) is not None


def test_missing_system_libs_abort_before_any_download(monkeypatch):
    """Missing libraries -> remedy raised and NO download is attempted."""
    monkeypatch.setattr(bs, "_missing_chromium_system_libs", lambda: ["nss3", "gbm"])
    # Presence is checked before the library gate; report "missing" so the
    # install path (and therefore the gate) is reached.
    monkeypatch.setattr(bs, "_chromium_present", lambda: False)
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append((a, k)))

    with pytest.raises(RuntimeError) as exc:
        bs.ensure_chromium_installed()

    msg = str(exc.value)
    assert "nss3" in msg
    assert "-m playwright install-deps chromium" in msg
    assert "sudo python -m playwright" not in msg
    assert "requests administrator access" in msg
    assert "apt-get install" in msg  # apt alternative line
    assert "Nothing was downloaded" in msg
    assert calls == []


@pytest.mark.parametrize(
    ("missing", "packages"),
    [
        (["atomic"], "libatomic1"),
        (["GL"], "libgl1"),
        (["nss3", "atomic", "GL"], "libatomic1 libgl1"),
    ],
)
def test_remedy_covers_what_playwright_does_not_install(monkeypatch, missing, packages):
    """install-deps installs neither library and needs libatomic to start (#2998)."""
    monkeypatch.setattr(bs.sys, "platform", "linux")
    monkeypatch.setattr(
        bs.ctypes.util, "find_library", lambda name: None if name in missing else name
    )
    monkeypatch.setattr(bs, "_runs_without", lambda soname: False)

    with pytest.raises(RuntimeError) as exc:
        bs._require_linux_system_libs()

    msg = str(exc.value)
    assert f"({', '.join(missing)})" in msg
    apt = msg.index(f"sudo apt-get install -y {packages}\n")
    if "nss3" in missing:
        assert apt < msg.index("-m playwright install-deps chromium")
    else:
        assert "install-deps" not in msg


@pytest.mark.parametrize(
    ("error", "works"),
    [
        (None, True),  # opencv-python-headless
        (ModuleNotFoundError("No module named 'cv2'"), True),
        (ImportError("libGL.so.1: cannot open shared object file"), False),
    ],
)
def test_missing_libgl_matters_only_if_opencv_needs_it(monkeypatch, error, works):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name != "cv2":
            return real_import(name, *args, **kwargs)
        if error is not None:
            raise error
        return object()

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert bs._runs_without("GL") is works


@pytest.mark.parametrize(("returncode", "works"), [(0, True), (127, False)])
def test_missing_libatomic_matters_only_if_the_driver_needs_it(
    monkeypatch, returncode, works
):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, returncode),
    )
    assert bs._runs_without("atomic") is works
    assert bs._runs_without("nss3") is False


def test_linux_remedy_quotes_the_exact_python_environment(monkeypatch):
    """The remedy survives spaces and does not depend on a PATH entry."""
    monkeypatch.setattr(bs.sys, "executable", "/opt/OpenAdapt Tool/bin/python3")
    monkeypatch.setattr(bs, "_missing_chromium_system_libs", lambda: ["nss3"])

    with pytest.raises(RuntimeError) as exc:
        bs._require_linux_system_libs()

    msg = str(exc.value)
    assert (
        "'/opt/OpenAdapt Tool/bin/python3' -m playwright install-deps chromium" in msg
    )
    assert "sudo python" not in msg


def test_browser_download_failure_uses_the_exact_python_environment(monkeypatch):
    """The CDN remedy must work when Playwright is not exposed on PATH."""
    monkeypatch.setattr(bs.sys, "executable", "/opt/OpenAdapt Tool/bin/python3")
    monkeypatch.setattr(bs, "_chromium_present", lambda: False)
    monkeypatch.setattr(bs, "_missing_chromium_system_libs", lambda: [])

    def fail_download(*_args, **_kwargs):
        raise bs.subprocess.CalledProcessError(1, "playwright")

    monkeypatch.setattr(bs.subprocess, "run", fail_download)

    with pytest.raises(RuntimeError) as exc:
        bs._install_chromium()

    assert "'/opt/OpenAdapt Tool/bin/python3' -m playwright install chromium" in str(
        exc.value
    )


def test_public_setup_copy_states_the_linux_dependency_boundary():
    """README and tutorial do not promise an unconditional first download."""
    root = Path(__file__).parents[1]
    readme = (root / "README.md").read_text()
    tutorial = (root / "docs" / "TUTORIAL.md").read_text()

    assert "checks the Chromium host libraries before" in readme
    assert "A minimal Linux host may need" in tutorial
    assert "exact Python environment" in readme
    assert "exact Python environment" in tutorial
    assert "sudo python -m playwright" not in readme + tutorial


def test_present_system_libs_do_not_block_install(monkeypatch):
    """Empty probe result -> the normal download path proceeds unchanged."""
    monkeypatch.setattr(bs, "_chromium_present", lambda: False)
    monkeypatch.setattr(bs, "_missing_chromium_system_libs", lambda: [])
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k: calls.append(cmd))

    bs.ensure_chromium_installed()

    assert len(calls) == 1
    assert calls[0][1:] == ["-m", "playwright", "install", "chromium"]


def test_opt_out_bypasses_the_library_gate(monkeypatch):
    """OPENADAPT_FLOW_NO_AUTO_INSTALL skips both the lib probe and download."""
    monkeypatch.setenv(bs.NO_AUTO_INSTALL_ENV, "1")

    def _boom():
        raise AssertionError("probe must not run when opted out")

    monkeypatch.setattr(bs, "_missing_chromium_system_libs", _boom)
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append((a, k)))

    bs.ensure_chromium_installed()

    assert calls == []


def test_headed_bundled_launch_does_not_deadlock(monkeypatch):
    """A headed launch takes the guard, then ensure_chromium_installed takes it
    again. With a plain Lock that second acquire never returned, so every
    first headed launch (record --url) hung before the browser opened."""
    import threading

    monkeypatch.setattr(bs, "_chromium_present", lambda: True)
    monkeypatch.setattr(bs, "require_browser_support", lambda: None)
    monkeypatch.setattr(bs, "_bundled_ready", set())
    done = threading.Event()

    def launch():
        bs.ensure_bundled_chromium(headless=False)
        done.set()

    threading.Thread(target=launch, daemon=True).start()
    assert done.wait(timeout=10), "ensure_bundled_chromium(headless=False) hung"
    assert False in bs._bundled_ready
