"""Before-keystroke and before-click guards (#2807, #2809, #2813).

* #2807: a field that already holds text the recording never saw ("Smith")
  is refused before typing, so "Jones" can't land as "SmithJones".
* #2809: unguarded Windows typing starts only in the window the last click
  focused; the runtime focus probe refuses with a real backend class.
* #2813: an unprofiled run never clicks an irreversible step on a frame that
  never settled; a reversible step records ``starting_state_settled=False``.
"""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest

from openadapt_flow.ir import ActionKind, Step, Workflow
from openadapt_flow.runtime.replay.confirming import Confirming
from openadapt_flow.runtime.replayer import Replayer
from openadapt_flow.vision.settle import SettleResult, SettleSeed
from tests.test_replayer import FakeBackend, FakeVision, Match, click_step, make_png


@pytest.fixture()
def bundle(tmp_path):
    bundle_dir = tmp_path / "bundle"
    (bundle_dir / "templates").mkdir(parents=True)
    (bundle_dir / "templates" / "btn.png").write_bytes(make_png((50, 20)))
    return bundle_dir


@pytest.fixture()
def run_dir(tmp_path):
    return tmp_path / "run"


# -- #2807: typing into a field that already holds text ----------------------


def _type_run(backend, bundle, run_dir):
    vision = FakeVision()
    vision.template_results = [
        Match(point=(110, 105), region=(100, 100, 50, 20), confidence=0.95)
    ]
    workflow = Workflow(
        name="wf",
        steps=[
            click_step(),
            Step(id="t1", intent="type surname", action=ActionKind.TYPE, param="name"),
        ],
    )
    return Replayer(backend, vision=vision).run(
        workflow, params={"name": "Jones"}, bundle_dir=bundle, run_dir=run_dir
    )


def test_a_prefilled_field_is_refused_before_any_keystroke(bundle, run_dir):
    backend = FakeBackend()
    backend._text_value = "Smith"  # a search box that kept its last query

    report = _type_run(backend, bundle, run_dir)

    typed = report.results[1]
    assert report.success is False
    assert typed.safety_halt is True
    assert typed.input_verified is False
    assert "already holds text" in (typed.error or "")
    assert [a for a in backend.actions if a[0] == "type"] == []
    assert backend._text_value == "Smith"


def test_an_empty_field_still_types_and_verifies(bundle, run_dir):
    backend = FakeBackend()

    report = _type_run(backend, bundle, run_dir)

    assert report.success is True
    assert report.results[1].input_verified is True
    assert backend._text_value == "Jones"


# -- #2809: Windows typing goes only to the window the click focused ---------


@pytest.fixture
def windows_agent(monkeypatch):
    """The Windows agent's physical-input seam with a scripted foreground."""

    from openadapt_flow.backends.win_agent import server

    state = SimpleNamespace(
        foreground=(101, 202),
        typed="",
        clicks=0,
        pressed=[],
        window_at=lambda _x, _y: 101,
        during_pointer=lambda: None,  # what else happens while the mouse acts
    )
    fake = types.ModuleType("pyautogui")

    def click(*_args, **_kwargs):
        state.clicks += 1
        state.during_pointer()

    def write(text, **_kwargs):
        state.typed += text

    fake.click = click
    fake.write = write
    fake.press = lambda key: state.pressed.append([key])
    fake.hotkey = lambda *keys: state.pressed.append(list(keys))
    fake.moveTo = fake.mouseDown = lambda *_args, **_kwargs: None
    fake.mouseUp = lambda *_args, **_kwargs: state.during_pointer()
    user32 = SimpleNamespace(
        window_from_point=lambda x, y: state.window_at(x, y),
        ancestor=lambda hwnd, _flag: hwnd,
        pid_of=lambda hwnd: {101: 202, 303: 404}.get(hwnd, 0),
    )
    monkeypatch.setattr(server, "_user32_factory", lambda: user32)
    monkeypatch.setitem(sys.modules, "pyautogui", fake)
    monkeypatch.setattr(server, "_foreground_window_identity", lambda: state.foreground)
    monkeypatch.setattr(server.time, "sleep", lambda _delay: None)
    monkeypatch.setitem(server._INPUT_TARGET, "window", None)
    monkeypatch.setitem(server._KEY_TARGET, "process", None)
    return state


def test_windows_typing_refuses_a_window_that_came_up_after_the_click(
    windows_agent,
):
    from openadapt_flow.backends.win_agent.server import (
        AgentRequestError,
        _perform_input,
    )

    _perform_input({"action": "click", "x": 10, "y": 20})
    windows_agent.foreground = (303, 404)  # a notification took the front

    with pytest.raises(AgentRequestError) as error:
        _perform_input({"action": "type_text", "text": "Jones", "interval_s": 0})

    assert error.value.code == "input_focus_not_target"
    assert windows_agent.typed == ""


def test_windows_typing_goes_to_the_window_the_click_focused(windows_agent):
    from openadapt_flow.backends.win_agent.server import _perform_input

    _perform_input({"action": "click", "x": 10, "y": 20})
    _perform_input({"action": "type_text", "text": "Jones", "interval_s": 0})

    assert windows_agent.typed == "Jones"


_CLICK = {"action": "click", "x": 10, "y": 20}
_DRAG = {"action": "drag", "x": 1, "y": 2, "end_x": 3, "end_y": 4}


@pytest.mark.parametrize("pointer", [_CLICK, _DRAG], ids=["click", "drag"])
@pytest.mark.parametrize("keys", [["enter"], ["ctrl", "s"], ["alt", "f4"]])
def test_windows_keys_never_go_to_another_app(windows_agent, pointer, keys):
    from openadapt_flow.backends.win_agent.server import (
        AgentRequestError,
        _perform_input,
    )

    _perform_input(pointer)
    windows_agent.foreground = (303, 404)  # another app took the front

    with pytest.raises(AgentRequestError) as error:
        _perform_input({"action": "press", "keys": keys})

    assert error.value.code == "input_focus_not_target"
    assert windows_agent.pressed == []


def test_windows_keys_are_refused_when_the_foreground_is_unknown(windows_agent):
    from openadapt_flow.backends.win_agent.server import (
        AgentRequestError,
        _perform_input,
    )

    _perform_input(_CLICK)
    windows_agent.foreground = None

    with pytest.raises(AgentRequestError) as error:
        _perform_input({"action": "press", "keys": ["enter"]})

    assert error.value.code == "input_focus_unavailable"
    assert windows_agent.pressed == []


@pytest.mark.parametrize("pointer", [_CLICK, _DRAG], ids=["click", "drag"])
@pytest.mark.parametrize("window", [0, 999], ids=["no window", "no process"])
def test_windows_keys_are_refused_after_a_click_on_an_unknown_app(
    windows_agent, pointer, window
):
    from openadapt_flow.backends.win_agent.server import (
        AgentRequestError,
        _perform_input,
    )

    windows_agent.window_at = lambda _x, _y: window
    windows_agent.foreground = None
    _perform_input(pointer)
    windows_agent.foreground = (303, 404)  # readable again, but is it the app?

    with pytest.raises(AgentRequestError) as error:
        _perform_input({"action": "press", "keys": ["enter"]})

    assert error.value.code == "input_focus_unavailable"
    assert windows_agent.pressed == []


@pytest.mark.parametrize("foreground", [(303, 404), None])
@pytest.mark.parametrize("pointer", [_CLICK, _DRAG], ids=["click", "drag"])
def test_windows_keys_bind_to_the_app_under_the_pointer(
    windows_agent, pointer, foreground
):
    from openadapt_flow.backends.win_agent.server import (
        AgentRequestError,
        _perform_input,
    )

    # Another app comes up, or nothing is in front, while the mouse acts.
    windows_agent.during_pointer = lambda: setattr(
        windows_agent, "foreground", foreground
    )
    _perform_input(pointer)
    windows_agent.foreground = (303, 404)

    with pytest.raises(AgentRequestError) as error:
        _perform_input({"action": "press", "keys": ["enter"]})
    assert error.value.code == "input_focus_not_target"
    assert windows_agent.pressed == []

    windows_agent.foreground = (101, 202)  # the clicked app came to the front
    _perform_input({"action": "press", "keys": ["enter"]})
    assert windows_agent.pressed == [["enter"]]


def test_windows_keys_bind_to_the_app_a_drag_starts_in(windows_agent):
    from openadapt_flow.backends.win_agent.server import (
        AgentRequestError,
        _perform_input,
    )

    windows_agent.window_at = lambda x, _y: 101 if x == _DRAG["x"] else 303
    _perform_input(_DRAG)
    _perform_input({"action": "press", "keys": ["enter"]})
    assert windows_agent.pressed == [["enter"]]

    windows_agent.foreground = (303, 404)  # the app the drag ended in
    with pytest.raises(AgentRequestError) as error:
        _perform_input({"action": "press", "keys": ["enter"]})
    assert error.value.code == "input_focus_not_target"


def test_windows_keys_reach_a_dialog_the_same_app_opened(windows_agent):
    from openadapt_flow.backends.win_agent.server import _perform_input

    _perform_input(_CLICK)
    windows_agent.foreground = (105, 202)  # a new window, the same process
    _perform_input({"action": "press", "keys": ["enter"]})

    assert windows_agent.pressed == [["enter"]]


@pytest.mark.parametrize(
    "switch", [["alt", "tab"], ["ctrl", "alt", "tab"], ["win", "r"], ["win"]]
)
def test_windows_input_follows_a_chord_that_switches_apps(windows_agent, switch):
    from openadapt_flow.backends.win_agent.server import _perform_input

    _perform_input(_CLICK)
    _perform_input({"action": "press", "keys": switch})
    windows_agent.foreground = (303, 404)  # the app the chord brought up
    _perform_input({"action": "type_text", "text": "Jones", "interval_s": 0})
    _perform_input({"action": "press", "keys": ["enter"]})

    assert windows_agent.typed == "Jones"
    assert windows_agent.pressed == [switch, ["enter"]]


@pytest.mark.parametrize(
    "keys", [["enter", "win"], ["tab", "alt"], ["alt", "enter", "tab"]]
)
def test_windows_keys_before_the_switch_never_go_to_another_app(windows_agent, keys):
    from openadapt_flow.backends.win_agent.server import (
        AgentRequestError,
        _perform_input,
    )

    _perform_input(_CLICK)
    windows_agent.foreground = (303, 404)

    with pytest.raises(AgentRequestError) as error:
        _perform_input({"action": "press", "keys": keys})

    assert error.value.code == "input_focus_not_target"
    assert windows_agent.pressed == []


def test_the_focus_probe_refuses_with_the_real_remote_display_backend():
    from openadapt_flow.backends.remote_display import (
        RemoteDisplayBackend,
        RemoteDisplayError,
    )
    from tests.test_remote_display_backend import FakeClient

    client = FakeClient(frontmost=False)  # another app holds the keyboard
    backend = RemoteDisplayBackend(client=client, settle_s=0.0)
    step = Step(id="t1", intent="type MRN", action=ActionKind.TYPE, text="24682")

    refusal = Confirming._active_window_focus_refusal(
        SimpleNamespace(backend=backend), step
    )
    assert refusal is not None and "no longer holds active focus" in refusal
    # The backend's own typing path refuses too, before any key code.
    with pytest.raises(RemoteDisplayError):
        backend.type_text("24682")
    assert [c for c in client.calls if c[0] in ("type", "key")] == []


# -- #2813: a frame that never settled ---------------------------------------


class _NeverSettlesVision(FakeVision):
    """A page kept busy forever (an open stream): settle always times out."""

    SettleSeed = SettleSeed

    def wait_settled_seeded(self, backend, seed):
        del seed
        return SettleResult(
            png=backend.screenshot(),
            settled=False,
            stable_frames=0,
            required_frames=2,
            elapsed_s=3.0,
            phash="",
            captured_at=0.0,
        )


def _unsettled_run(risk, bundle, run_dir):
    vision = _NeverSettlesVision()
    vision.template_results = [
        Match(point=(110, 105), region=(100, 100, 50, 20), confidence=0.95)
    ]
    backend = FakeBackend()
    report = Replayer(backend, vision=vision).run(
        Workflow(name="wf", steps=[click_step(risk=risk)]),
        bundle_dir=bundle,
        run_dir=run_dir,
    )
    return report, backend


def test_an_irreversible_step_never_clicks_on_an_unsettled_frame(bundle, run_dir):
    report, backend = _unsettled_run("irreversible", bundle, run_dir)

    save = report.results[0]
    assert report.success is False
    assert save.safety_halt is True
    assert save.starting_state_settled is False
    assert "never stopped changing" in (save.error or "")
    assert backend.actions == []


def test_a_reversible_step_records_the_unsettled_frame(bundle, run_dir):
    report, backend = _unsettled_run("reversible", bundle, run_dir)

    assert report.results[0].starting_state_settled is False
    assert backend.actions == [("click", 110, 105, False)]


def test_the_gate_off_reports_unknown_when_the_facade_cannot_say():
    host = SimpleNamespace(require_settled=False, _last_settle_settled=None)
    step = Step(id="s", intent="save", action=ActionKind.CLICK, risk="irreversible")

    frame, error, settled = Confirming._wait_starting_state_settled.__wrapped__(
        host, b"png", step
    )
    assert (frame, error, settled) == (b"png", None, None)


def test_a_settled_result_is_kept_for_the_gate():
    host = Replayer.__new__(Replayer)
    host.vision = SimpleNamespace(
        SettleSeed=SettleSeed,
        wait_settled_seeded=lambda backend, seed: SettleResult(
            png=b"f",
            settled=True,
            stable_frames=2,
            required_frames=2,
            elapsed_s=0.1,
            phash="",
            captured_at=0.0,
        ),
    )
    host.backend = None
    assert host._settle_seeded() == b"f"
    assert host._last_settle_settled is True
