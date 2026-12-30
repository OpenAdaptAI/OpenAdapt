"""Local window adapter contracts and isolated X11 smoke test."""

import os
import subprocess
from dataclasses import replace

import pytest
from PIL import Image

from openadapt_capture import live_window as live
from openadapt_capture.window_capture import TargetWindow, WindowCaptureError, WindowTarget


def test_exact_screenshot(monkeypatch):
    window = TargetWindow(2, "app", "", 3, (0, 0, 20, 10), process_start_time=1)
    current = window
    monkeypatch.setattr(live, "resolve_window", lambda target: current)
    monkeypatch.setattr(live, "capture_window", lambda w: Image.new("RGB", (20, 10)))
    with pytest.raises(ValueError):
        live.WindowFrames(replace(window, process_start_time=None), screenshot=True)
    with pytest.raises(ValueError):
        live.WindowFrames(replace(window, window_id=-1), screenshot=True)
    with pytest.raises(ValueError):
        live.WindowFrames(replace(window, window_id=True), screenshot=True)
    with pytest.raises(ValueError):
        live.WindowFrames(replace(window, bounds=(0, 0, 0, 10)), screenshot=True)
    source = live.WindowFrames(window, screenshot=True)
    assert source.read()[0] == 1
    current = replace(window, process_start_time=2)
    with pytest.raises(WindowCaptureError):
        source.read()
    source.close()
    monkeypatch.setattr(
        live, "resolve_window", lambda target: pytest.fail("must not resolve after close")
    )
    with pytest.raises(WindowCaptureError, match="closed"):
        source.read()


@pytest.mark.skipif(not os.getenv("OA_TEST_XVFB"), reason="requires private Xvfb")
def test_private_x11(monkeypatch):
    import xcffib
    import xcffib.xproto as x

    # Act as a minimal EWMH manager only on a disposable server.
    with subprocess.Popen(
        [os.environ["OA_TEST_XVFB"], "-displayfd", "1", "-nolisten", "tcp"],
        stdout=subprocess.PIPE,
    ) as server:
        try:
            display = server.stdout.readline().strip()
            assert display.isdigit()
            monkeypatch.setenv("DISPLAY", ":" + display.decode())
            monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
            monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
            conn = xcffib.connect()
            root = conn.get_setup().roots[0]
            wid = conn.generate_id()
            c = conn.core
            c.CreateWindow(
                root.root_depth,
                wid,
                root.root,
                5,
                5,
                80,
                40,
                0,
                x.WindowClass.InputOutput,
                root.root_visual,
                x.CW.BackPixel,
                [root.white_pixel],
            )
            for owner, name, kind, value in [
                (root.root, "_NET_CLIENT_LIST", x.Atom.WINDOW, wid),
                (wid, "_NET_WM_PID", x.Atom.CARDINAL, os.getpid()),
            ]:
                atom = c.InternAtom(False, len(name), name).reply().atom
                c.ChangeProperty(x.PropMode.Replace, owner, atom, kind, 32, 1, [value])
            c.MapWindow(wid)
            c.GetInputFocus().reply()
            window = live.resolve_window(WindowTarget(window_id=wid))
            assert window and window.pid == os.getpid()
            source = live.WindowFrames(window, screenshot=True)
            assert source.read()[2].size == (80, 40)
            c.ConfigureWindow(wid, x.ConfigWindow.X, [15])
            c.GetInputFocus().reply()
            with pytest.raises(WindowCaptureError):
                source.read()
            source.close()
            conn.disconnect()
        finally:
            server.terminate()
