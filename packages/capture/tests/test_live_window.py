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


def test_stream_refresh_keeps_source_sequence_and_rejects_stale_pixels(monkeypatch):
    window = TargetWindow(2, "app", "", 3, (0, 0, 20, 10), process_start_time=1)
    monkeypatch.setattr(live.sys, "platform", "darwin")
    monkeypatch.setattr(live, "prepare_macos_window_capture_runtime", lambda: None)
    monkeypatch.setattr(live, "resolve_window", lambda _target: window)
    monkeypatch.setattr(live, "_display_seconds", float)
    images = []
    for stamp, refreshed_after in [(10, None), (20, 19), (20, 21)]:
        image = Image.new("RGB", (20, 10))
        image.info.update(openadapt_stream_sequence=1, openadapt_pixel_display_time=stamp)
        if refreshed_after is not None:
            image.info["openadapt_stream_refreshed_after"] = refreshed_after
        images.append(image)
    requests = []

    class Stream:
        def __init__(self, **_kwargs):
            pass

        def request_fresh(self):
            requests.append(True)

        def capture(self, selected, *, refresh_check):
            assert selected is window
            refresh_check()
            return images.pop(0)

    monkeypatch.setattr(live, "_MacOSScreenCaptureKitStream", Stream)
    source = live.WindowFrames(window)
    assert source.read()[:2] == (1, 10)
    source.request_fresh()
    assert requests == [True]
    assert source.read()[:2] == (2, 20)
    with pytest.raises(WindowCaptureError, match="refresh did not return new"):
        source.read()
