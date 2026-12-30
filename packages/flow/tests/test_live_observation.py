"""Headless, synthetic observation and authoring safety contracts."""

import io
import json
import threading
import time
from dataclasses import replace

import pytest
from PIL import Image, ImageDraw

from openadapt_flow.agent.authoring import AuthoringBridge
from openadapt_flow.agent.bridge import BridgeError
from openadapt_flow.agent.live import TOOLS, LiveTools
from openadapt_flow.remote_frame_contract import RemoteFrameContract
from openadapt_flow.vision.live import Expired, LiveObservation, Lost, Surface

TARGET = Surface(
    7, 19, 100, "private-session", "context", (0, 0, 32, 16), 2, (0, 0, 64, 32)
)


class Source:
    binding = (7, 19, 100, TARGET.bounds)

    def __init__(self):
        self.closed = threading.Event()
        self.pending = threading.Event()
        self.surface = TARGET
        self.seq = 0

    def send(self, color="white", *, age=0, seq=None, image=None):
        self.seq += 1
        self.value = (
            seq if seq is not None else self.seq,
            time.monotonic() - age,
            image or Image.new("RGB", TARGET.size, color),
        )
        self.pending.set()

    def read(self):
        if not self.pending.wait(3) or self.closed.is_set():
            raise OSError
        self.pending.clear()
        return self.value

    def close(self):
        self.closed.set()
        self.pending.set()


@pytest.fixture
def pair():
    source = Source()
    contract = RemoteFrameContract(
        frame_width=64, frame_height=32, volatile_regions=((60, 0, 4, 32),)
    )
    session = LiveObservation(
        TARGET,
        source,
        guard=lambda: source.surface,
        contract=contract,
        classify=lambda im: {(255, 0, 0): "modal", (0, 0, 0): "loading"}.get(
            im.getpixel((0, 0)), "ready"
        ),
        max_age=1.5,
    ).start()
    try:
        yield source, session
    finally:
        session.stop()


def test_noise_loading_and_stable(pair):
    source, session = pair
    source.send()
    obs = session.wait()
    noise = Image.new("RGB", TARGET.size, "white")
    noise.putpixel((63, 1), (0, 0, 0))
    source.send(image=noise)
    newer = session.wait(since=source.value[1])
    assert (
        newer.evidence_sha256 != obs.evidence_sha256 and newer.revision == obs.revision
    )
    with pytest.raises(TimeoutError):
        session.wait(after=obs, timeout=0.02)
    source.send("black")
    loading = session.wait(after=obs)
    assert loading.phase == "loading"
    with pytest.raises(TimeoutError):
        session.wait(quiet=0.01, timeout=0.02)
    source.send("green")
    first_ready = session.wait(after=loading)
    time.sleep(0.015)
    source.send("green")
    final = session.wait(after=loading, quiet=0.01)
    assert final.sequence > first_ready.sequence
    assert final.phase == "ready" and final.revision == 3
    with pytest.raises(Expired):
        session.inspect(obs, lambda _: True)
    with pytest.raises(Lost):
        session.wait(after=replace(final, generation="other"))


@pytest.mark.parametrize(
    "change",
    [
        None,
        dict(session="reconnect"),
        dict(context_epoch="changed"),
        dict(pid=17),
        dict(window_id=33),
        dict(process_start=200),
        dict(bounds=(1, 0, 32, 16)),
        dict(viewport=(0, 0, 60, 30)),
    ],
)
def test_guard_latches_loss(pair, change):
    source, session = pair
    source.send()
    obs = session.wait()
    source.surface = replace(TARGET, **change) if change else None
    with pytest.raises(Lost):
        session.wait()
    source.surface = TARGET
    with pytest.raises(Lost):
        session.inspect(obs, lambda _: True)
    assert source.closed.is_set()


@pytest.mark.parametrize(
    "bad",
    [
        dict(age=3),
        dict(age=-1),
        dict(seq=1),
        dict(image=Image.new("RGB", (1, 1))),
        dict(seq=0),
    ],
)
def test_reject_bad_delivery(pair, bad):
    source, session = pair
    source.send()
    session.wait()
    source.send(**bad)
    assert source.closed.wait(1)
    with pytest.raises(Lost):
        session.wait()


def test_modal_interrupts_even_outside_comparison(pair):
    source, session = pair
    source.send("red")
    assert session.wait(quiet=0.1).phase == "modal"
    assert source.closed.wait(1)


def test_pause_interrupts_wait(pair):
    source, session = pair
    source.send()
    obs = session.wait()
    timer = threading.Timer(0.02, session.pause)
    timer.start()
    with pytest.raises(Lost):
        session.wait(after=obs)
    assert source.closed.wait(1)


def test_local_anchor(pair):
    source, session = pair
    image = Image.new("RGB", TARGET.size, "white")
    ImageDraw.Draw(image).polygon([(21, 10), (24, 21), (32, 16)], fill="black")
    buf = io.BytesIO()
    image.crop((20, 9, 34, 23)).save(buf, format="PNG")
    source.send(image=image)
    assert session.locate(session.wait(), buf.getvalue()) == (20, 9, 14, 14)


def test_opt_in_projection_and_preflight(pair):
    source, session = pair

    class Local:
        def observe(self):
            return {"backend": "web", "tree": [], "secret": "private-session"}

        def click(self, **kw):
            pytest.fail("must not deliver")

    normal = AuthoringBridge(Local())
    checks = []
    live = LiveTools(session, preflight=lambda *args: checks.append(args) or False)
    bridge = AuthoringBridge(Local(), live=live)
    assert {s.name for s in bridge.list_tool_specs()} - {
        s.name for s in normal.list_tool_specs()
    } == set(TOOLS)
    assert bridge.dispatch("observe") == normal.dispatch("observe")
    source.send()
    result = bridge.dispatch("observe_current")
    assert "private-session" not in json.dumps(result)
    assert result["complete"] and result["status"] == "ready"
    with pytest.raises(BridgeError):
        bridge.dispatch("click", {"x": 1, "y": 1})
    assert len(checks) == 1
    with pytest.raises(BridgeError):
        bridge.dispatch("observe_current", {"window_id": 11})
    bridge.dispatch("stop_observation")
    assert source.closed.wait(1)
    with pytest.raises(BridgeError):
        bridge.dispatch("observe_current")


def test_runner_only_screenshot_subscription():
    from openadapt_flow.vision.live import PinnedScreenshots

    calls = []

    def grab(surface):
        assert surface == TARGET
        out = io.BytesIO()
        Image.new("RGB", surface.size, "white" if calls else "blue").save(out, "PNG")
        calls.append(surface)
        return out.getvalue()

    stream = LiveObservation(
        TARGET,
        PinnedScreenshots(TARGET, grab),
        guard=lambda: TARGET,
        classify=lambda _: "ready",
    ).start()
    try:
        first = stream.wait()
        events = stream.changes(first, timeout=1)
        assert next(events).revision == first.revision + 1
    finally:
        stream.stop()


def test_click_rechecks_after_preflight(pair):
    source, session = pair

    def preflight(*_):
        source.surface = None
        return True

    class Local:
        def click(self, **kw):
            pytest.fail("lost surface")

    bridge = AuthoringBridge(Local(), live=LiveTools(session, preflight=preflight))
    source.send()
    bridge.dispatch("observe_current")
    with pytest.raises(BridgeError):
        bridge.dispatch("click", {"x": 1, "y": 2})
    assert source.closed.wait(1)


def test_expiry_and_incomplete_status(pair, monkeypatch):
    source, session = pair
    source.send()
    first = session.wait()
    with monkeypatch.context() as temp:
        temp.setattr(time, "monotonic", lambda: first.expires_at)
        with pytest.raises(Expired):
            session.inspect(first, lambda _: True)
    bad = Image.new("RGB", TARGET.size)
    bad.info["openadapt_frame_status"] = "idle"
    source.send(image=bad)
    assert source.closed.wait(1)


def test_enabled_observation_does_not_replace_page_settle(pair):
    from openadapt_flow.vision.settle import wait_settled_result

    source, session = pair
    source.send()
    session.wait()

    class Page:
        def page_quiescent(self, window_s):
            return True

        def screenshot(self):
            out = io.BytesIO()
            Image.new("RGB", TARGET.size).save(out, "PNG")
            return out.getvalue()

    assert wait_settled_result(Page(), interval_s=0.01).mode == "page"


def test_latched_modal_stays_latched_after_expiry(pair, monkeypatch):
    source, session = pair
    source.send("red")
    modal = session.wait(quiet=0.1)
    assert modal.phase == "modal"
    assert source.closed.wait(1)
    with monkeypatch.context() as temp:
        temp.setattr(time, "monotonic", lambda: modal.expires_at + 1.0)
        again = session.wait(timeout=0.05)
        assert again == modal and again.phase == "modal"
    session.stop()
    with pytest.raises(Lost):
        session.wait(timeout=0.05)


def test_inspect_rejects_volatile_frames_and_input_can_recheck(pair):
    source, session = pair
    source.send("white")
    obs = session.wait()

    def during_inspect(image):
        # Simulate a volatile-only refresh arriving while local analysis runs.
        noise = Image.new("RGB", TARGET.size, "white")
        noise.putpixel((63, 1), (12, 34, 56))
        source.send(image=noise)
        time.sleep(0.02)
        return image.getpixel((0, 0))

    with pytest.raises(Expired):
        session.inspect(obs, during_inspect)
    exact = session.wait(since=source.value[1])
    assert exact.revision == obs.revision

    def during_inspect_real_change(image):
        source.send("green")
        time.sleep(0.02)
        return True

    with pytest.raises(Expired):
        session.inspect(exact, during_inspect_real_change)

    # Now verify LiveTools.before_input survives a volatile-only poll tick.
    latest = session.wait()
    clicks = []

    class Local:
        def click(self, **kw):
            clicks.append(kw)
            return {"status": "ok"}

    def preflight(o, name, args):
        noise = Image.new("RGB", TARGET.size, "green")
        noise.putpixel((63, 2), (99, 0, 0))
        source.send(image=noise)
        time.sleep(0.02)
        return o.revision == latest.revision

    bridge = AuthoringBridge(Local(), live=LiveTools(session, preflight=preflight))
    bridge.dispatch("observe_current")
    # Volatile-only frame between observe_current and click must not reject click.
    noise = Image.new("RGB", TARGET.size, "green")
    noise.putpixel((63, 3), (77, 0, 0))
    source.send(image=noise)
    time.sleep(0.02)
    bridge.dispatch("click", {"x": 5, "y": 6})
    assert clicks == [{"x": 5, "y": 6}]

    # A meaningful change between observe_current and click must still be refused.
    source.send("green")
    bridge.dispatch("observe_current")
    source.send("white")
    time.sleep(0.02)
    with pytest.raises(BridgeError):
        bridge.dispatch("click", {"x": 5, "y": 6})


def test_live_tools_dispatch_errors_and_unstarted_session():
    source = Source()
    session = LiveObservation(
        TARGET,
        source,
        guard=lambda: source.surface,
        classify=lambda _: "ready",
    )
    with pytest.raises(Lost, match="not started"):
        session.wait(timeout=0.05)

    session.start()
    try:
        tools = LiveTools(session, preflight=lambda *_: False)
        with pytest.raises(BridgeError, match="observe_current required"):
            tools.dispatch("wait_for_change")
        with pytest.raises(BridgeError, match="unknown observation tool"):
            tools.dispatch("not_a_tool")
    finally:
        session.stop()


def test_surface_rejects_booleans_and_bad_bounds():
    with pytest.raises(ValueError):
        Surface(True, 19, 100, "s", "e", (0, 0, 32, 16), 1, (0, 0, 32, 16))
    with pytest.raises(ValueError):
        Surface(7, 19, 100, "s", "e", (0, 0, 0, 16), 1, (0, 0, 1, 1))


def test_find_template_image_matches_find_template_and_contract_modes():
    from openadapt_flow.vision.match import find_template, find_template_image

    image = Image.new("RGB", (120, 80), "white")
    ImageDraw.Draw(image).polygon([(51, 20), (54, 31), (62, 26)], fill="black")
    tpl_buf = io.BytesIO()
    image.crop((50, 19, 64, 33)).save(tpl_buf, format="PNG")
    scr_buf = io.BytesIO()
    image.save(scr_buf, format="PNG")

    region = (40, 10, 40, 40)
    m_png = find_template(
        scr_buf.getvalue(),
        tpl_buf.getvalue(),
        search_region=region,
        prefer_near=(50, 19),
    )
    m_img = find_template_image(
        image, tpl_buf.getvalue(), search_region=region, prefer_near=(50, 19)
    )
    assert m_png is not None and m_img is not None
    assert m_img.region == m_png.region == (50, 19, 14, 14)
    assert m_img.point == m_png.point

    contract = RemoteFrameContract(
        frame_width=120, frame_height=80, volatile_regions=((0, 0, 10, 10),)
    )
    assert contract.comparison_image(image.convert("L")).mode == "RGB"
    assert contract.comparison_image(image.convert("RGBA")).mode == "RGB"
