"""Actual authoring bridge delivery races with a synthetic local capture source."""

import threading
import time

import pytest
from PIL import Image

from openadapt_flow.agent.authoring import (
    AuthoringBridge,
    ThreadOwnedSession,
    _BackendOwnerThread,
)
from openadapt_flow.agent.bridge import BridgeError
from openadapt_flow.agent.live import LiveTools
from openadapt_flow.remote_frame_contract import RemoteFrameContract
from openadapt_flow.vision.live import LiveObservation, Surface

TARGET = Surface(7, 19, 100, "synthetic", "context", (0, 0, 32, 16), 2, (0, 0, 64, 32))


class Source:
    binding = (7, 19, 100, TARGET.bounds)

    def __init__(self):
        self.pending = threading.Event()
        self.closed = threading.Event()
        self.sequence = 0

    def send(self, color="white", *, image=None):
        self.sequence += 1
        stamp = time.monotonic()
        self.value = (
            self.sequence,
            stamp,
            image or Image.new("RGB", TARGET.size, color),
        )
        self.pending.set()
        return stamp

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
    stream = LiveObservation(
        TARGET,
        source,
        guard=lambda: TARGET,
        contract=RemoteFrameContract(
            frame_width=64, frame_height=32, volatile_regions=((60, 0, 4, 32),)
        ),
        classify=lambda _: "ready",
        max_age=1.5,
    ).start()
    try:
        yield source, stream
    finally:
        stream.stop()


def _thread_call(fn):
    result = []
    done = threading.Event()

    def run():
        try:
            result.append(fn())
        except BaseException as exc:
            result.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, result, done


def test_queued_owner_click_never_executes_after_stop_ack(pair):
    source, stream = pair
    owner = _BackendOwnerThread()
    entered, release = threading.Event(), threading.Event()
    calls, checks = [], []

    class Local:
        def click(self, **kw):
            calls.append(kw)

    live = LiveTools(stream, preflight=lambda *args: checks.append(args) or True)
    bridge = AuthoringBridge(ThreadOwnedSession(owner, Local()), live=live)
    source.send()
    bridge.dispatch("observe_current")

    def blocked():
        entered.set()
        assert release.wait(3)

    blocker, _, _ = _thread_call(lambda: owner.call(blocked))
    assert entered.wait(1)
    click, result, done = _thread_call(
        lambda: bridge.dispatch("click", {"x": 2, "y": 3})
    )
    try:
        # Wait until the real owner queue has an input, not just a scheduled thread.
        deadline = time.monotonic() + 1
        while owner._jobs.empty() and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not owner._jobs.empty()
        assert bridge.dispatch("stop_observation")["status"] == "stopped"
        assert not done.is_set()
    finally:
        release.set()
        click.join(3)
        blocker.join(3)
        owner.stop()
    assert done.is_set() and isinstance(result[0], BridgeError)
    assert calls == checks == []


def test_stop_ack_waits_for_already_entered_owner_delivery(pair):
    source, stream = pair
    owner = _BackendOwnerThread()
    entered, release = threading.Event(), threading.Event()
    calls, checks = [], []

    class Local:
        def click(self, **kw):
            entered.set()
            assert release.wait(3)
            calls.append(kw)
            return {"status": "ok"}

    def preflight(*args):
        checks.append(threading.current_thread())
        return True

    live = LiveTools(stream, preflight=preflight)
    bridge = AuthoringBridge(ThreadOwnedSession(owner, Local()), live=live)
    source.send()
    bridge.dispatch("observe_current")
    click, result, _ = _thread_call(lambda: bridge.dispatch("click", {"x": 2, "y": 3}))
    assert entered.wait(1)
    stop, stopped, ack = _thread_call(lambda: bridge.dispatch("stop_observation"))
    try:
        assert live._stopped.wait(1)
        assert not ack.is_set(), (
            "stop must not acknowledge before entered delivery exits"
        )
    finally:
        release.set()
        click.join(3)
        stop.join(3)
        owner.stop()
    assert result[0]["status"] == "ok"
    assert stopped[0]["status"] == "stopped"
    assert checks == [owner._thread]
    assert calls == [{"x": 2, "y": 3}]


def test_post_delivery_quiet_wait_ignores_predelivery_change(pair):
    source, stream = pair
    source.send()
    baseline = stream.wait()
    pre_delivery = []

    class Local:
        def click(self, **kw):
            source.send("green")
            pre_delivery.append(stream.wait(after=baseline).captured_at)
            time.sleep(0.02)
            return {"status": "ok"}

    bridge = AuthoringBridge(Local(), live=LiveTools(stream, preflight=lambda *_: True))
    bridge.dispatch("observe_current")
    bridge.dispatch("click", {"x": 2, "y": 3})
    completed = time.monotonic()
    wait, result, done = _thread_call(lambda: bridge.dispatch("wait_for_stable_state"))
    try:
        # A visually changed frame sampled inside the action is not post-delivery.
        assert not done.wait(0.12)
        first = source.send("green")
        assert first >= completed
        assert not done.wait(0.11), "one post-delivery sample cannot settle"
        second = source.send("green")
        assert done.wait(2)
        assert result[0]["status"] == "ready"
        assert result[0]["captured_at"] >= second > pre_delivery[0]
        assert result[0]["changed_since_input"] is True
    finally:
        wait.join(2)


def test_preflight_receives_exact_current_evidence(pair):
    source, stream = pair
    checks = []

    class Local:
        def click(self, **kw):
            return {"status": "ok"}

    bridge = AuthoringBridge(
        Local(),
        live=LiveTools(stream, preflight=lambda obs, *_: checks.append(obs) or True),
    )
    source.send()
    old = bridge.dispatch("observe_current")
    image = Image.new("RGB", TARGET.size, "white")
    image.putpixel((63, 1), (1, 2, 3))
    stamp = source.send(image=image)
    current = stream.wait(since=stamp)
    assert current.revision == old["revision"]
    assert current.evidence_sha256 != old["evidence_sha256"]
    bridge.dispatch("click", {"x": 2, "y": 3})
    assert checks[0].evidence_sha256 == current.evidence_sha256
    assert checks[0].captured_at >= stamp


def test_uncertain_type_error_never_retries_delivered_input(pair):
    source, stream = pair
    calls = []

    class Local:
        def click(self, **kw):
            calls.append(kw)
            raise TypeError("simulated ambiguous error after delivery")

    bridge = AuthoringBridge(Local(), live=LiveTools(stream, preflight=lambda *_: True))
    source.send()
    bridge.dispatch("observe_current")
    with pytest.raises(BridgeError):
        bridge.dispatch("click", {"node_id": "n_" + "a" * 8, "x": 1, "y": 2})
    # The real click may have delivered, so no signature retry/fallback.
    assert len(calls) == 1
    with pytest.raises(BridgeError):
        bridge.dispatch("click", {"x": 1, "y": 2})
    assert len(calls) == 1


def test_stop_requested_inside_preflight_refuses_without_deadlock(pair):
    source, stream = pair
    calls = []

    class Local:
        def click(self, **kw):
            calls.append(kw)

    def preflight(*_):
        live.stop()
        return True

    live = LiveTools(stream, preflight=preflight)
    bridge = AuthoringBridge(Local(), live=live)
    source.send()
    bridge.dispatch("observe_current")
    with pytest.raises(BridgeError, match="stop requested inside active delivery"):
        bridge.dispatch("click", {"x": 1, "y": 2})
    assert not calls and source.closed.is_set()
    assert bridge.dispatch("stop_observation")["status"] == "stopped"


def test_modal_sampled_inside_click_interrupts_post_delivery_wait():
    source = Source()
    with_stream = LiveObservation(
        TARGET,
        source,
        guard=lambda: TARGET,
        classify=lambda im: "modal" if im.getpixel((0, 0)) == (255, 0, 0) else "ready",
        max_age=1.5,
    ).start()
    try:
        source.send()

        class Local:
            def click(self, **kw):
                source.send("red")
                assert with_stream.wait(after=baseline).phase == "modal"
                return {"status": "ok"}

        bridge = AuthoringBridge(
            Local(), live=LiveTools(with_stream, preflight=lambda *_: True)
        )
        baseline = with_stream.wait()
        bridge.dispatch("observe_current")
        bridge.dispatch("click", {"x": 2, "y": 3})
        result = bridge.dispatch("wait_for_stable_state")
        assert result["status"] == "modal"
        assert result["changed_since_input"]
        with pytest.raises(BridgeError):
            bridge.dispatch("click", {"x": 2, "y": 3})
    finally:
        with_stream.stop()


@pytest.mark.parametrize(
    "method,arguments", [("click", {"x": 2, "y": 3}), ("type", {"text": "draft"})]
)
def test_already_queued_input_cannot_rebind_to_concurrent_observation(
    pair, method, arguments
):
    source, stream = pair
    owner = _BackendOwnerThread()
    entered, release = threading.Event(), threading.Event()
    calls, checks = [], []

    class Local:
        def click(self, **kw):
            calls.append(kw)

        def type_agent(self, **kw):
            calls.append(kw)

    live = LiveTools(stream, preflight=lambda *args: checks.append(args) or True)
    bridge = AuthoringBridge(ThreadOwnedSession(owner, Local()), live=live)
    source.send()
    first = bridge.dispatch("observe_current")

    def blocked():
        entered.set()
        assert release.wait(3)

    blocker, _, _ = _thread_call(lambda: owner.call(blocked))
    assert entered.wait(1)
    delivery, result, done = _thread_call(lambda: bridge.dispatch(method, arguments))
    try:
        deadline = time.monotonic() + 1
        while owner._jobs.empty() and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not owner._jobs.empty()
        sent = source.send("green")
        stream.wait(since=sent)
        newer = bridge.dispatch("observe_current")
        assert newer["revision"] != first["revision"]
    finally:
        release.set()
        delivery.join(3)
        blocker.join(3)
        owner.stop()
    assert done.is_set() and isinstance(result[0], BridgeError)
    assert calls == checks == []


def test_modal_committed_during_final_guard_refuses_click():
    source = Source()
    calls = []
    trigger = threading.Event()
    on_owner = threading.current_thread()
    check_count = 0

    def guard():
        nonlocal check_count
        if trigger.is_set() and threading.current_thread() is on_owner:
            check_count += 1
            # Trigger on the final unlocked guard in validate, after
            # the first locked evidence check. Never block the worker.
            if check_count == 3:
                source.send("red")
                assert source.closed.wait(1)
        return TARGET

    stream = LiveObservation(
        TARGET,
        source,
        guard=guard,
        classify=lambda im: "modal" if im.getpixel((0, 0)) == (255, 0, 0) else "ready",
        max_age=1.5,
    ).start()
    try:
        source.send()

        def preflight(*_):
            trigger.set()
            return True

        class Local:
            def click(self, **kw):
                calls.append(kw)

        bridge = AuthoringBridge(Local(), live=LiveTools(stream, preflight=preflight))
        bridge.dispatch("observe_current")
        with pytest.raises(BridgeError):
            bridge.dispatch("click", {"x": 2, "y": 3})
        assert source.closed.is_set()
        assert not calls
    finally:
        stream.stop()


def test_stop_requested_inside_observation_guard_refuses_without_deadlock():
    source = Source()
    trigger = threading.Event()
    attempt_thread = []

    def guard():
        if trigger.is_set() and threading.current_thread() is attempt_thread[0]:
            live.stop()
        return TARGET

    stream = LiveObservation(
        TARGET,
        source,
        guard=guard,
        classify=lambda _: "ready",
        max_age=1.5,
    ).start()
    live = LiveTools(stream, preflight=lambda *_: True)
    try:
        source.send()
        stream.wait()

        def attempt():
            attempt_thread.append(threading.current_thread())
            trigger.set()
            return live.dispatch("observe_current")

        thread, result, done = _thread_call(attempt)
        assert done.wait(1), "a synchronous Stop in the guard must not deadlock"
        thread.join(1)
        assert isinstance(result[0], BridgeError)
        assert source.closed.is_set()
        assert live.dispatch("stop_observation")["status"] == "stopped"
    finally:
        stream.stop()


def test_preflight_timeout_is_never_retried(pair):
    source, stream = pair
    calls, checks = [], []

    class Local:
        def click(self, **kw):
            calls.append(kw)

    def preflight(*args):
        checks.append(args)
        if len(checks) == 1:
            raise TimeoutError("uncertain host authorization")
        return True

    bridge = AuthoringBridge(Local(), live=LiveTools(stream, preflight=preflight))
    source.send()
    bridge.dispatch("observe_current")
    with pytest.raises(BridgeError):
        bridge.dispatch("click", {"x": 2, "y": 3})
    assert len(checks) == 1 and not calls
