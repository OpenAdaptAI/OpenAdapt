"""A desktop approval reads the app's text fields by value (#2189).

On the hosted Windows governed run, two reads of an unchanged Patient Notes
window gave different OCR words: the caret in the search box split "Neil"
into "i n", and the title bar's close button read as "x" once and not the
next time. Every resumed approval then halted on a form that had not
changed. Real OCR on rendered frames here: a caret or a title-bar glyph must
not change the digest, while a changed value still must, whether it is in a
text field (read through UI Automation) or anywhere else in the window (read
by OCR).
"""

from __future__ import annotations

import hashlib
import io
import sys
import types
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw, ImageFont

import openadapt_flow.vision as vision
from openadapt_flow.approval_mode.form_state import (
    approval_form_state,
    approval_window_fields,
    screen_text_state,
    window_fields_state,
)
from openadapt_flow.backends.win_agent.native_value import (
    PROOF_SCHEMA,
    NativeOwner,
    NativeRead,
    valid_value_proof,
)
from openadapt_flow.backends.windows_backend import (
    CLIENT_VALUE_READ_CONTRACT,
    WindowsBackend,
)


def _proof(text, hwnd=100, pid=10):
    raw = text.encode("utf-16-le", errors="surrogatepass")
    return {
        "schema": PROOF_SCHEMA,
        "method": "uia-value+wm-gettext",
        "hwnd": hwnd,
        "pid": pid,
        "thread": 5,
        "utf16_units": len(raw) // 2,
        "sha256_utf16le": hashlib.sha256(raw).hexdigest(),
        "native_reads": 2,
        "uia_reads": 2,
    }


def _proved_fields(answer):
    if "status" in answer:
        answer.setdefault("refusal", None)
    for field in answer["fields"]:
        field["value_identity"] = (
            "a" * 64 if field["kind"] in {"edit", "value"} else None
        )
        field["value_proof"] = (
            _proof(field["text"]) if field["kind"] in {"edit", "value"} else None
        )
    return answer


def _without_proofs(fields):
    return [
        {
            key: value
            for key, value in field.items()
            if key not in {"value_proof", "value_identity"}
        }
        for field in fields
    ]


SIZE = (1024, 768)
WINDOW = (0, 0, 1024, 720)
TITLE_BAR = (0, 0, 1024, 30)
SEARCH = (20, 44, 480, 26)
NOTE = (20, 340, 600, 120)
ROW = (20, 100, 600, 40)
CELLS = [(20, 100, 200, 40), (220, 100, 200, 40), (420, 100, 200, 40)]


def _font(size: int):
    for name in ("DejaVuSans.ttf", "Arial.ttf", "/System/Library/Fonts/Helvetica.ttc"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _frame(
    *,
    search: str = "Neil",
    caret: bool = False,
    close_hover: bool = False,
    banner: str = "Patient: Neil Sorenson (1984-03-12)",
    note: str = "BP 128/82; follow-up in 2 weeks",
    clock: str = "7:27 PM",
    row_fill: tuple[int, int, int] = (0, 120, 215),
    dose: str = "Dose: 12 | 5",
) -> bytes:
    image = Image.new("RGB", SIZE, "white")
    draw = ImageDraw.Draw(image)
    font = _font(20)
    draw.text((8, 4), "Patient Notes - Benchmark Harness", fill="black", font=font)
    if close_hover:
        draw.rectangle((976, 0, 1023, 29), fill=(232, 17, 35))
        draw.text((992, 3), "X", fill="white", font=font)
    else:
        draw.text((994, 3), "x", fill="black", font=font)
    draw.rectangle(
        (SEARCH[0], SEARCH[1], SEARCH[0] + SEARCH[2], SEARCH[1] + SEARCH[3]),
        outline="gray",
    )
    draw.text((SEARCH[0] + 4, SEARCH[1] + 2), search, fill="black", font=font)
    if caret:
        draw.line(
            (SEARCH[0] + 44, SEARCH[1] + 4, SEARCH[0] + 44, SEARCH[1] + 22),
            fill="black",
            width=2,
        )
    # The selected grid row: its highlight dims when the window loses focus.
    draw.rectangle((ROW[0], ROW[1], ROW[0] + ROW[2], ROW[1] + ROW[3]), fill=row_fill)
    for (cx, _cy, _cw, _ch), cell in zip(CELLS, ("Neil", "Sorenson", "1984-03-12")):
        draw.text((cx + 4, ROW[1] + 8), cell, fill="white", font=font)
    draw.text((20, 600), dose, fill="black", font=font)
    draw.text((20, 300), banner, fill="black", font=font)
    draw.rectangle(
        (NOTE[0], NOTE[1], NOTE[0] + NOTE[2], NOTE[1] + NOTE[3]), outline="gray"
    )
    draw.text((NOTE[0] + 4, NOTE[1] + 4), note, fill="black", font=font)
    draw.text((20, 500), "Save Note", fill="black", font=font)
    draw.rectangle((0, 720, SIZE[0], SIZE[1]), fill=(32, 32, 32))
    draw.text((900, 732), clock, fill="white", font=font)
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def _fields(
    *,
    search: str = "Neil",
    note: str = "BP 128/82; follow-up in 2 weeks",
    selected: str = "selected",
):
    cells = [
        {"kind": "text", "rect": rect, "text": text, "state": None}
        for rect, text in zip(CELLS, ("Neil", "Sorenson", "1984-03-12"))
    ]
    return _proved_fields(
        {
            "bounds": WINDOW,
            "fields": [
                {
                    "kind": "title_bar",
                    "rect": TITLE_BAR,
                    "text": "Patient Notes - Benchmark Harness",
                    "state": None,
                },
                {"kind": "edit", "rect": SEARCH, "text": search, "state": None},
                {"kind": "state", "rect": ROW, "text": "", "state": selected},
                *cells,
                {"kind": "edit", "rect": NOTE, "text": note, "state": None},
            ],
        }
    )


def _state(fields=None, **frame):
    return window_fields_state(vision, _frame(**frame), fields or _fields())


def test_a_caret_or_a_title_bar_glyph_leaves_the_form_unchanged():
    before = _state()
    assert before is not None and before[0] == "window_fields"
    assert _state(caret=True) == before
    assert _state(close_hover=True) == before
    assert _state(caret=True, close_hover=True, clock="7:28 PM") == before


def test_a_dimmed_selection_highlight_leaves_the_form_unchanged():
    # The window lost focus while the item waited: the selected row turns
    # grey, its cells read the same through UIA.
    assert _state(row_fill=(204, 204, 204)) == _state()


@pytest.mark.parametrize(
    "fields,frame",
    [
        (
            _fields(note="BP 138/82; follow-up in 2 weeks"),
            {"note": "BP 138/82; follow-up in 2 weeks"},
        ),
        (_fields(note="BP 138/82; follow-up in 2 weeks"), {}),
        (_fields(search="Nell"), {"search": "Nell"}),
        (None, {"banner": "Patient: Neil Sorensen (1983-01-19)"}),
        (None, {"dose": "Dose: 1 | 25"}),
        (_fields(selected="unselected"), {}),
    ],
    ids=[
        "note-value",
        "note-value-not-yet-painted",
        "search-value",
        "banner-by-ocr",
        "adjacent-numbers-by-ocr",
        "selection",
    ],
)
def test_a_changed_value_changes_the_form(fields, frame):
    before = _state()
    after = _state(fields, **frame)
    assert before is not None and after is not None
    assert before != after


def test_a_moved_field_or_window_changes_the_form():
    before = _state()
    moved = _fields()
    moved["fields"][-1] = {**moved["fields"][-1], "rect": (20, 341, 600, 120)}
    assert _state(moved) != before
    window = {**_fields(), "bounds": (0, 0, 1024, 719)}
    assert _state(window) != before


def test_a_field_covers_only_its_own_pixels():
    # A field rectangle that the agent reported over the banner would hide
    # the banner from OCR; its rectangle is then part of the digest, and
    # its value must be read. The banner change still shows through the
    # other channel: a different field set is a different digest.
    covering = _fields()
    covering["fields"].append(
        {
            "kind": "edit",
            "rect": (20, 296, 500, 30),
            "text": "",
            "state": None,
            "value_proof": _proof(""),
            "value_identity": "a" * 64,
        }
    )
    assert _state(covering) != _state()


def test_a_window_that_reads_nothing_is_unreadable():
    blank = io.BytesIO()
    Image.new("RGB", SIZE, "white").save(blank, format="PNG")
    empty = {"bounds": WINDOW, "fields": []}
    assert window_fields_state(vision, blank.getvalue(), empty) is None
    off = {"bounds": (2000, 0, 10, 10), "fields": []}
    assert window_fields_state(vision, _frame(), off) is None


_RESULTS = [
    SimpleNamespace(step_id="s1", resolution=SimpleNamespace(point=(40, 50))),
    SimpleNamespace(step_id="save", resolution=SimpleNamespace(point=(9, 9))),
]


def test_fields_are_read_for_the_window_without_the_save_step():
    asked = []

    def fields(exclude_step, points):
        asked.append((exclude_step, points))
        return _fields()

    backend = SimpleNamespace(
        approval_form_fields=fields,
        approval_form_region=lambda *_a: (0, 0, 1024, 720),
    )
    frame = _frame()
    state = approval_form_state(backend, vision, frame, "save", _RESULTS)
    assert asked == [("save", [(40, 50)])]
    assert state == window_fields_state(vision, frame, _fields())


@pytest.mark.parametrize(
    "answer",
    [None, "fields", {"bounds": WINDOW}, {"bounds": WINDOW, "fields": [], "x": 1}],
    ids=["none", "not-a-dict", "missing", "extra"],
)
def test_an_advertised_but_unavailable_field_channel_never_downgrades_to_ocr(answer):
    backend = SimpleNamespace(
        approval_form_fields=lambda *_a: answer,
        approval_form_region=lambda *_a: WINDOW,
    )
    frame = _frame()
    assert approval_window_fields(backend, "save", _RESULTS) is None
    assert screen_text_state(vision, frame, [WINDOW]) is not None
    assert approval_form_state(backend, vision, frame, "save", _RESULTS) is None


def test_a_request_and_recheck_through_different_channels_never_match():
    frame = _frame()
    by_fields = approval_form_state(
        SimpleNamespace(approval_form_fields=lambda *_a: _fields()),
        vision,
        frame,
        "save",
    )
    by_ocr = approval_form_state(
        SimpleNamespace(approval_form_region=lambda *_a: WINDOW),
        vision,
        frame,
        "save",
    )
    assert by_fields is not None and by_ocr is not None
    assert by_fields[0] != by_ocr[0] and by_fields != by_ocr


# -- WindowsBackend -----------------------------------------------------------


def _windows_backend(captures, answer):
    backend = object.__new__(WindowsBackend)
    backend._verified_windows = dict(captures)
    backend._conflicted_windows = set()
    sent = []

    def post(path, payload):
        sent.append((path, payload))
        return SimpleNamespace(payload=answer)

    backend._post_typed_read = post
    return backend, sent


_GOOD = {
    "status": "ok",
    "window": {"hwnd": 7, "pid": 10, "bounds": [0, 0, 1024, 720]},
    "fields": [
        {
            "kind": "title_bar",
            "rect": [0, 0, 1024, 30],
            "text": "Patient Notes",
            "state": None,
        },
        {"kind": "edit", "rect": [20, 44, 480, 26], "text": "Neil", "state": None},
        {"kind": "state", "rect": [20, 100, 600, 40], "text": "", "state": "selected"},
    ],
}
_proved_fields(_GOOD)


def test_the_windows_backend_reads_the_fields_of_its_one_window():
    backend, sent = _windows_backend({"s1": (7, 10), "save": (99, 10)}, _GOOD)
    answer = backend.approval_form_fields("save")
    assert sent == [
        (
            "/window/form-fields",
            {"hwnd": 7, "pid": 10, "value_contract": CLIENT_VALUE_READ_CONTRACT},
        )
    ]
    assert answer is not None
    assert answer["bounds"] == (0, 0, 1024, 720)
    assert valid_value_proof(
        answer["fields"][1]["text"], answer["fields"][1]["value_proof"]
    )
    assert {**answer, "fields": _without_proofs(answer["fields"])} == {
        "bounds": (0, 0, 1024, 720),
        "fields": [
            {
                "kind": "title_bar",
                "rect": (0, 0, 1024, 30),
                "text": "Patient Notes",
                "state": None,
            },
            {"kind": "edit", "rect": (20, 44, 480, 26), "text": "Neil", "state": None},
            {
                "kind": "state",
                "rect": (20, 100, 600, 40),
                "text": "",
                "state": "selected",
            },
        ],
    }


def _bad(**change):
    answer = {**_GOOD, "fields": [dict(f) for f in _GOOD["fields"]]}
    for key, value in change.items():
        if key.startswith("field_"):
            answer["fields"][1][key[len("field_") :]] = value
        else:
            answer[key] = value
    return answer


@pytest.mark.parametrize(
    "captures,answer",
    [
        ({}, _GOOD),
        ({"s1": (7, 10), "s2": (8, 10)}, _GOOD),
        ({"s1": (7, 10)}, None),
        ({"s1": (7, 10)}, {**_GOOD, "window": None}),
        (
            {"s1": (7, 10)},
            {**_GOOD, "window": {"hwnd": 8, "pid": 10, "bounds": [0, 0, 9, 9]}},
        ),
        ({"s1": (7, 10)}, {**_GOOD, "extra": 1}),
        ({"s1": (7, 10)}, _bad(fields="x")),
        ({"s1": (7, 10)}, _bad(field_kind="button")),
        ({"s1": (7, 10)}, _bad(field_text=None)),
        ({"s1": (7, 10)}, _bad(field_rect=[20, 44, True, 26])),
        ({"s1": (7, 10)}, _bad(field_rect=[20, 44, 0, 26])),
        ({"s1": (7, 10)}, _bad(field_extra=1)),
        ({"s1": (7, 10)}, _bad(field_state="maybe")),
    ],
    ids=[
        "none-verified",
        "two-windows",
        "no-answer",
        "no-window",
        "other-window",
        "extra-key",
        "fields-not-a-list",
        "unknown-kind",
        "no-text",
        "bool-rect",
        "empty-rect",
        "extra-field-key",
        "unknown-state",
    ],
)
def test_the_windows_backend_refuses_doubtful_fields(captures, answer):
    backend, _sent = _windows_backend(captures, answer)
    assert backend.approval_form_fields("save") is None


# -- win_agent ----------------------------------------------------------------


class _Rect:
    def __init__(self, left, top, right, bottom):
        self.left, self.top, self.right, self.bottom = left, top, right, bottom


_UNSUPPORTED_PROPERTY = object()
_DEFAULT_PASSWORD = object()


class _Control:
    next_hwnd = 100

    def __init__(
        self,
        control_type,
        *,
        bounds=(0, 0, 10, 10),
        value=None,
        offscreen=False,
        name="",
        children=(),
        selected=None,
        toggle=None,
        password=_DEFAULT_PASSWORD,
    ):
        self.NativeWindowHandle = _Control.next_hwnd
        _Control.next_hwnd += 1
        self.ProcessId = 10
        self.AutomationId = ""
        self.ClassName = "SyntheticNativeControl"
        self.parent = None
        self.native_override = None
        if password is _DEFAULT_PASSWORD:
            # Non-value providers need not implement IsPassword, even on the
            # window root. A synthetic value provider answers explicitly.
            password = (
                _UNSUPPORTED_PROPERTY
                if value is None
                and control_type
                in {"WindowControl", "ButtonControl", "PaneControl", "TextControl"}
                else False
            )
        self.IsPassword = password
        self._selected = selected
        self._toggle = toggle
        self.ControlTypeName = control_type
        self.BoundingRectangle = _Rect(*bounds)
        self.IsOffscreen = offscreen
        self.Name = name
        self._value = value
        self._children = list(children)

    def GetRuntimeId(self):
        return [42, self.NativeWindowHandle]

    def GetParentControl(self):
        return self.parent

    def GetChildren(self):
        return self._children

    def GetPropertyValueEx(self, property_id, ignore_default):
        assert ignore_default == 1
        if property_id == 30019:
            return self.IsPassword
        if property_id == 30022:
            return self.IsOffscreen
        if property_id == 30041:
            return self._toggle is not None
        if property_id == 30036:
            return self._selected is not None
        assert property_id == 30043
        return self._value is not None

    def GetValuePattern(self):
        if self._value is None:
            raise RuntimeError("no value pattern")
        return SimpleNamespace(
            Value=self._value, IsReadOnly=getattr(self, "read_only", False)
        )

    def GetSelectionItemPattern(self):
        if self._selected is None:
            raise RuntimeError("no selection item pattern")
        return SimpleNamespace(IsSelected=self._selected)

    def GetTogglePattern(self):
        if self._toggle is None:
            raise RuntimeError("no toggle pattern")
        return SimpleNamespace(ToggleState=self._toggle)


class _Desktop:
    def __init__(self, extra_windows=()):
        self.windows = {7: (10, (0, 0, 1024, 720), True, False)}
        for hwnd, entry in extra_windows:
            self.windows[hwnd] = entry

    def per_monitor_dpi(self):
        return True

    def virtual_origin(self):
        return (0, 0)

    def top_level_windows(self):
        return list(self.windows)

    def is_window(self, hwnd):
        return hwnd in self.windows

    def pid_of(self, hwnd):
        return self.windows[hwnd][0]

    def rect(self, hwnd):
        return self.windows[hwnd][1]

    def is_visible(self, hwnd):
        return self.windows[hwnd][2]

    def is_cloaked(self, hwnd):
        return self.windows[hwnd][3]


class _Init:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None


def _window(*children):
    return _Control(
        "WindowControl",
        bounds=(0, 0, 1024, 720),
        name="Patient Notes",
        children=children,
    )


def _agent(monkeypatch, window, desktop=None):
    # Only the agent module sees Windows; pytest's own paths stay POSIX.
    import os

    import openadapt_flow.backends.win_agent.server as agent_server

    monkeypatch.setattr(
        agent_server, "os", types.SimpleNamespace(**{**vars(os), "name": "nt"})
    )
    monkeypatch.setattr(agent_server, "_user32_factory", lambda: desktop or _Desktop())
    import openadapt_flow.backends.win_agent.native_value as native

    monkeypatch.setattr(
        native, "is_uia_not_supported", lambda raw: raw is _UNSUPPORTED_PROPERTY
    )
    controls = {}

    def attach(control, parent=None):
        control.parent = parent
        controls[control.NativeWindowHandle] = control
        for child in control._children:
            attach(child, control)

    if window is not None:
        window.NativeWindowHandle = 7
        attach(window)

    class Reader:
        def owner(self, hwnd):
            return NativeOwner(hwnd, controls[hwnd].ProcessId, 5)

        def read(self, owner, *, guard):
            guard()
            control = controls[owner.hwnd]
            value = (
                control._value
                if control.native_override is None
                else control.native_override
            )
            units = len(value.encode("utf-16-le", errors="surrogatepass")) // 2
            return NativeRead(owner, units, units, value)

    monkeypatch.setattr(native, "Win32TextReader", Reader)
    auto = types.SimpleNamespace(
        ControlFromHandle=lambda hwnd: controls.get(hwnd),
        ControlsAreSame=lambda first, second: first is second,
        UIAutomationInitializerInThread=_Init,
    )
    monkeypatch.setitem(sys.modules, "uiautomation", auto)
    client = types.SimpleNamespace(gen_dir="unset")
    monkeypatch.setitem(sys.modules, "comtypes", types.SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "comtypes.client", client)

    def perform(operation, payload):
        if operation in {"read", "window-form-fields"}:
            payload = {"value_contract": CLIENT_VALUE_READ_CONTRACT, **payload}
        return agent_server._perform_uia(operation, payload)

    return perform


def test_the_agent_reads_the_title_bar_and_every_readable_text_field(monkeypatch):
    row = _Control(
        "CustomControl",
        bounds=(20, 140, 620, 180),
        selected=True,
        children=[
            _Control("DataItemControl", bounds=(20, 140, 220, 180), value="Neil"),
            _Control("DataItemControl", bounds=(220, 140, 420, 180), value=""),
            # A cell whose only text is its position name: not read, so its
            # pixels stay in the OCR.
            _Control(
                "DataItemControl",
                bounds=(420, 140, 620, 180),
                value="",
                name="dob Row 0",
            ),
        ],
    )
    window = _window(
        _Control(
            "TitleBarControl",
            bounds=(0, 0, 1024, 30),
            children=[_Control("ButtonControl", name="Close")],
        ),
        _Control(
            "PaneControl",
            bounds=(0, 30, 1024, 720),
            children=[
                _Control("EditControl", bounds=(20, 44, 500, 70), value="Neil"),
                _Control(
                    "EditControl",
                    bounds=(20, 80, 500, 100),
                    value="hidden",
                    offscreen=True,
                ),
                # A password box: no value, so its pixels stay in the OCR.
                _Control("EditControl", bounds=(20, 110, 500, 130), value=""),
                row,
                _Control(
                    "DocumentControl", bounds=(20, 340, 620, 460), value="BP 128/82"
                ),
                _Control(
                    "TextControl", bounds=(20, 300, 500, 320), name="Patient: Neil"
                ),
                _Control(
                    "CheckBoxControl",
                    bounds=(20, 470, 200, 490),
                    name="Urgent",
                    toggle=1,
                ),
                # A pane with no text of its own is not a field.
                _Control("PaneControl", bounds=(700, 40, 900, 90)),
            ],
        ),
    )
    perform = _agent(monkeypatch, window)
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    assert answer["window"] == {"hwnd": 7, "pid": 10, "bounds": [0, 0, 1024, 720]}
    assert all(
        valid_value_proof(f["text"], f["value_proof"])
        for f in answer["fields"]
        if f["value_proof"] is not None
    )
    assert _without_proofs(answer["fields"]) == [
        {
            "kind": "title_bar",
            "rect": [0, 0, 1024, 30],
            "text": "Patient Notes",
            "state": None,
        },
        {"kind": "edit", "rect": [20, 44, 480, 26], "text": "Neil", "state": None},
        {"kind": "edit", "rect": [20, 110, 480, 20], "text": "", "state": None},
        {"kind": "state", "rect": [20, 140, 600, 40], "text": "", "state": "selected"},
        {"kind": "text", "rect": [20, 140, 200, 40], "text": "Neil", "state": None},
        {"kind": "text", "rect": [220, 140, 200, 40], "text": "", "state": None},
        {"kind": "text", "rect": [420, 140, 200, 40], "text": "", "state": None},
        {
            "kind": "edit",
            "rect": [20, 340, 600, 120],
            "text": "BP 128/82",
            "state": None,
        },
        {
            "kind": "text",
            "rect": [20, 300, 480, 20],
            "text": "Patient: Neil",
            "state": None,
        },
        {"kind": "text", "rect": [20, 470, 180, 20], "text": "Urgent", "state": "on"},
    ]


@pytest.mark.parametrize(
    "extra",
    [
        [(8, (10, (100, 100, 300, 200), True, False))],
        [(8, (10, (100, 100, 300, 200), True, None))],
    ],
    ids=["another-app-window", "cloak-unknown"],
)
def test_the_agent_refuses_when_the_app_shows_another_window(monkeypatch, extra):
    window = _window(_Control("EditControl", bounds=(20, 44, 500, 70), value="Neil"))
    perform = _agent(monkeypatch, window, _Desktop(extra))
    assert perform("window-form-fields", {"hwnd": 7, "pid": 10})["window"] is None


def test_the_agent_ignores_hidden_or_cloaked_windows_and_other_apps(monkeypatch):
    window = _window(_Control("EditControl", bounds=(20, 44, 500, 70), value="Neil"))
    desktop = _Desktop(
        [
            (8, (10, (100, 100, 300, 200), False, False)),
            (9, (10, (100, 100, 300, 200), True, True)),
            (11, (99, (0, 720, 1024, 768), True, False)),
        ]
    )
    perform = _agent(monkeypatch, window, desktop)
    assert perform("window-form-fields", {"hwnd": 7, "pid": 10})["window"] is not None


def test_the_agent_refuses_a_walk_it_cannot_finish(monkeypatch):
    import openadapt_flow.backends.win_agent.server as agent_server

    monkeypatch.setattr(agent_server, "_MAX_UIA_NODES", 2)
    window = _window(*[_Control("PaneControl") for _ in range(5)])
    perform = _agent(monkeypatch, window)
    assert perform("window-form-fields", {"hwnd": 7, "pid": 10})["window"] is None


def test_the_agent_refuses_a_window_uia_cannot_open(monkeypatch):
    perform = _agent(monkeypatch, None)
    assert perform("window-form-fields", {"hwnd": 7, "pid": 10})["window"] is None
    assert perform("window-form-fields", {"hwnd": 7, "pid": 11})["window"] is None


def _windowless(control_type, value, *, read_only=True, **kwargs):
    """A control drawn by its parent: UIA value, no window of its own."""
    control = _Control(control_type, value=value, **kwargs)
    control.NativeWindowHandle = 0
    control.read_only = read_only
    return control


def _census_window():
    """The hosted Patient Notes window as UIA showed it (run 46355293928):
    the grid's header row and data row, and the title bar, have no window
    of their own; the text boxes, buttons and labels each have one."""

    headers = [
        _windowless(
            "HeaderControl", name, bounds=(20 + 200 * i, 60, 220 + 200 * i, 100)
        )
        for i, name in enumerate(("first", "last", "dob"))
    ]
    cells = [
        _windowless(
            "DataItemControl", value, bounds=(20 + 200 * i, 100, 220 + 200 * i, 140)
        )
        for i, value in enumerate(("Neil", "Sorenson", "1984-03-12"))
    ]
    header_row = _Control("CustomControl", bounds=(20, 60, 620, 100), children=headers)
    data_row = _Control(
        "CustomControl", bounds=(20, 100, 620, 140), selected=True, children=cells
    )
    for row in (header_row, data_row):
        row.NativeWindowHandle = 0
    grid = _Control(
        "TableControl", bounds=(20, 60, 630, 280), children=[header_row, data_row]
    )
    title = _windowless(
        "TitleBarControl",
        "Patient Notes - Benchmark Harness",
        bounds=(0, 0, 1024, 30),
        children=[
            _Control("ButtonControl", bounds=(900, 0, 940, 30), name="Minimize"),
            _Control("ButtonControl", bounds=(980, 0, 1020, 30), name="Close"),
        ],
    )
    for button in title._children:
        button.NativeWindowHandle = 0
    window = _window(
        _Control("EditControl", bounds=(20, 30, 500, 53), value="Neil"),
        _Control("ButtonControl", bounds=(510, 28, 610, 58), name="searchButton"),
        grid,
        _Control("TextControl", bounds=(20, 295, 220, 317), name="Clinical note:"),
        _Control("EditControl", bounds=(20, 320, 610, 440), value="BP 128/82"),
        _Control("ButtonControl", bounds=(510, 450, 610, 484), name="saveButton"),
        title,
    )
    return window, headers, cells, title


def test_the_patient_notes_census_projects_its_windowless_values_unverified(
    monkeypatch,
):
    # #2291 made every value-capable control prove its value through a second
    # source on its own window. The grid's three column headers and three
    # cells and the title bar have no window, so the whole read refused
    # (bound_identity_unavailable) and every governed approval on this app
    # halted. Their UIA values now enter the digest as their own kind,
    # unmasked and never complete; every control with a window still proves.
    window, headers, cells, title = _census_window()
    perform = _agent(monkeypatch, window)
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    assert answer["refusal"] is None
    fields = answer["fields"]
    unverified = [f for f in fields if f["kind"] == "uia_only_unverified"]
    assert [f["text"] for f in unverified] == [
        "first",
        "last",
        "dob",
        "Neil",
        "Sorenson",
        "1984-03-12",
        "Patient Notes - Benchmark Harness",
    ]
    assert all(
        f["value_proof"] is None and f["value_identity"] is None for f in unverified
    )
    edits = [f for f in fields if f["kind"] == "edit"]
    assert [f["text"] for f in edits] == ["Neil", "BP 128/82"]
    assert all(valid_value_proof(f["text"], f["value_proof"]) for f in edits)
    # The title bar's buttons still read by name under it.
    assert ("text", "Close") in [(f["kind"], f["text"]) for f in fields]


@pytest.mark.parametrize(
    "control_type", ["HeaderControl", "DataItemControl", "TitleBarControl"]
)
def test_each_windowless_kind_is_unverified_and_never_masked(monkeypatch, control_type):
    control = _windowless(control_type, "shown", bounds=(20, 140, 220, 180))
    perform = _agent(monkeypatch, _window(control))
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    assert _without_proofs(answer["fields"]) == [
        {
            "kind": "uia_only_unverified",
            "rect": [20, 140, 200, 40],
            "text": "shown",
            "state": None,
        }
    ]
    # Its pixels stay in the OCR read: nothing is painted over its rect.
    seen = []

    def ocr(png):
        with Image.open(io.BytesIO(png)) as image:
            seen.append(image.convert("RGB").getpixel((100, 160)))
        return []

    frame = io.BytesIO()
    Image.new("RGB", SIZE, (10, 20, 30)).save(frame, format="PNG")
    state = window_fields_state(
        SimpleNamespace(ocr=ocr),
        frame.getvalue(),
        {"bounds": (0, 0, 1024, 720), "fields": answer["fields"]},
    )
    assert seen == [(10, 20, 30)]
    assert state is not None and state[0] == "window_fields_uia_only_unverified"


def _refusal(monkeypatch, control):
    perform = _agent(monkeypatch, _window(control))
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    assert answer["window"] is None and answer["fields"] == []
    return answer["refusal"]["reason"]


@pytest.mark.parametrize(
    "password",
    [True, _UNSUPPORTED_PROPERTY, None],
    ids=["password", "status-unsupported", "status-missing"],
)
def test_a_windowless_password_or_unknown_status_still_refuses(monkeypatch, password):
    # The sensitivity guard runs before any probe of the control; a password
    # or an unknown status refuses at the first one, before any value read.
    class Unread(_Control):
        def GetValuePattern(self):
            raise AssertionError("no value read on a sensitive control")

    control = Unread("DataItemControl", value="secret", password=password)
    control.NativeWindowHandle = 0
    control.read_only = True
    assert _refusal(monkeypatch, control) in {
        "visibility_unknown",
        "password_or_password_status_unavailable",
    }


def test_a_windowless_editable_value_still_refuses(monkeypatch):
    control = _windowless("DataItemControl", "Neil", read_only=False)
    assert _refusal(monkeypatch, control) == "value_not_read_only"


def test_two_windowless_reads_that_disagree_refuse(monkeypatch):
    class Flicker(_Control):
        reads = 0

        def GetValuePattern(self):
            self.reads += 1
            return SimpleNamespace(
                Value="Neil" if self.reads == 1 else "Neil Sorenson", IsReadOnly=True
            )

    control = Flicker("DataItemControl", value="Neil")
    control.NativeWindowHandle = 0
    assert _refusal(monkeypatch, control) == "value_observation_changed"


def test_a_cell_sharing_its_grids_window_still_needs_a_proof(monkeypatch):
    # Only a control with no window at all is windowless. A cell that reports
    # its grid's window still owes a complete-value proof, and the grid's
    # window text is not the cell's value.
    cell = _Control("DataItemControl", bounds=(20, 140, 220, 180), value="Neil")
    cell.read_only = True
    grid = _Control("TableControl", bounds=(20, 60, 630, 280), children=[cell])
    perform = _agent(monkeypatch, _window(grid))
    cell.NativeWindowHandle = grid.NativeWindowHandle
    cell.native_override = ""
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    assert answer["window"] is None
    assert answer["refusal"]["reason"] == "bound_identity_unavailable"


def test_an_unverified_value_is_never_a_complete_value_or_read_back(monkeypatch):
    import openadapt_flow.backends.win_agent.native_value as native
    from openadapt_flow.approval_mode.window_fields import (
        valid_form_field,
        valid_value_observation,
    )

    cell = _windowless("DataItemControl", "Neil", bounds=(20, 140, 220, 180))
    cell.AutomationId = "cell"
    window = _window(cell)
    perform = _agent(monkeypatch, window)
    unverified = native.observe_uia_only_value(cell, identity=lambda: "scope")
    assert unverified.value == "Neil"
    assert unverified.complete is False and unverified.proof is None
    assert not valid_value_proof("Neil", unverified.proof)
    assert not valid_value_observation("Neil", unverified.proof, None)
    # The complete-value reader, which read-back and edit baselines use,
    # still refuses the same control.
    assert not native.observe_complete_value(cell, identity=lambda: "scope").complete
    sys.modules["uiautomation"].GetRootControl = lambda: window
    read = perform("read", {"locator": {"automation_id": "cell"}})
    assert not read.get("complete")
    # The wire format refuses an unverified field that claims a proof.
    field = {
        "kind": "uia_only_unverified",
        "rect": [20, 140, 200, 40],
        "text": "Neil",
        "state": None,
        "value_proof": _proof("Neil"),
        "value_identity": "a" * 64,
    }
    assert not valid_form_field(field)
    assert valid_form_field({**field, "value_proof": None, "value_identity": None})


def test_an_unverified_read_never_matches_a_proved_one():
    frame = io.BytesIO()
    Image.new("RGB", SIZE, "white").save(frame, format="PNG")
    no_words = SimpleNamespace(ocr=lambda _png: [])
    base = {
        "rect": [20, 140, 200, 40],
        "text": "Neil",
        "state": None,
        "value_proof": None,
        "value_identity": None,
    }
    unverified = window_fields_state(
        no_words,
        frame.getvalue(),
        {
            "bounds": (0, 0, 1024, 720),
            "fields": [{**base, "kind": "uia_only_unverified"}],
        },
    )
    proved = window_fields_state(
        no_words,
        frame.getvalue(),
        {
            "bounds": (0, 0, 1024, 720),
            "fields": [
                {
                    **base,
                    "kind": "edit",
                    "value_proof": _proof("Neil"),
                    "value_identity": "a" * 64,
                }
            ],
        },
    )
    assert unverified is not None and proved is not None
    assert unverified[0] != proved[0] and unverified[1] != proved[1]


@pytest.mark.parametrize(
    "control_type,source",
    [
        ("EditControl", "value"),
        ("DocumentControl", "value"),
        ("DataItemControl", "value"),
        ("TextControl", "name"),
        ("ButtonControl", "name"),
        ("TitleBarControl", "title"),
    ],
)
def test_every_masked_text_source_retains_an_edit_beyond_preview_length(
    monkeypatch, control_type, source
):
    # Same visible prefix, different stored suffix: the projection must not
    # turn these distinct forms into the same approval digest.
    import openadapt_flow.backends.win_agent.server as agent_server

    prefix = "x" * agent_server._MAX_READ_TEXT
    control = _Control(control_type, bounds=(20, 44, 500, 70))
    window = _window(control)
    perform = _agent(monkeypatch, window)
    frame = io.BytesIO()
    Image.new("RGB", SIZE, "white").save(frame, format="PNG")
    no_words = SimpleNamespace(ocr=lambda _png: [])

    def read(suffix):
        value = prefix + suffix
        if source == "title":
            window.Name = value
        elif source == "name":
            control.Name = value
        else:
            control._value = value
        answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
        assert answer["fields"][0]["text"] == value
        return window_fields_state(
            no_words,
            frame.getvalue(),
            {"bounds": WINDOW, "fields": answer["fields"]},
        )

    before, after = read("a"), read("b")
    assert before is not None and after is not None and before != after


@pytest.mark.parametrize(
    "control_type", ["CheckBoxControl", "RadioButtonControl", "TabItemControl"]
)
def test_a_stateful_control_with_unreadable_state_refuses_projection(
    monkeypatch, control_type
):
    control = _Control(control_type, name="Choice", bounds=(20, 44, 500, 70))
    original_property = control.GetPropertyValueEx
    control.GetPropertyValueEx = lambda property_id, ignore_default: (
        None
        if property_id in {30036, 30041}
        else original_property(property_id, ignore_default)
    )
    perform = _agent(monkeypatch, _window(control))
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    assert answer["window"] is None
    assert answer["fields"] == []


@pytest.mark.parametrize("failed_at", ["window", "control"])
def test_a_failed_child_read_never_turns_an_unknown_subtree_into_a_mask(
    monkeypatch, failed_at
):
    control = _Control("TextControl", name="Summary", bounds=(20, 44, 500, 70))
    window = _window(control)

    def failed():
        raise RuntimeError("provider cannot enumerate this subtree")

    (window if failed_at == "window" else control).GetChildren = failed
    perform = _agent(monkeypatch, window)
    assert perform("window-form-fields", {"hwnd": 7, "pid": 10})["window"] is None


def test_unsupported_password_on_nonvalue_root_and_button_keeps_real_fields(
    monkeypatch,
):
    class CaptionOnly(_Control):
        value_calls = 0

        def GetValuePattern(self):
            self.value_calls += 1
            raise AssertionError("a structural button has no value")

    button = CaptionOnly("ButtonControl", name="Synthetic caption")
    field = _Control("EditControl", value="synthetic field")
    field.AutomationId = "field"
    root = _window(button, field)
    perform = _agent(monkeypatch, root)
    assert root.GetPropertyValueEx(30019, 1) is _UNSUPPORTED_PROPERTY
    assert button.GetPropertyValueEx(30019, 1) is _UNSUPPORTED_PROPERTY
    projection = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    assert [(f["kind"], f["text"]) for f in projection["fields"]] == [
        ("text", "Synthetic caption"),
        ("edit", "synthetic field"),
    ]
    sys.modules["uiautomation"].GetRootControl = lambda: root
    read = perform("read", {"locator": {"automation_id": "field"}})
    assert read["complete"] and read["text"] == "synthetic field"
    assert button.value_calls == 0


@pytest.mark.parametrize("capability", [True, None, "malformed"])
def test_unproved_value_or_capability_on_structural_type_blocks_projection(
    monkeypatch, capability
):
    class Container(_Control):
        content_reads = 0

        @property
        def Name(self):
            self.content_reads += 1
            return "private fixture label"

        @Name.setter
        def Name(self, ignored):
            pass

        def GetValuePattern(self):
            self.content_reads += 1
            raise AssertionError("an unknown value must remain unread")

        def GetPropertyValueEx(self, prop, ignore):
            if prop == 30043:
                return capability
            return super().GetPropertyValueEx(prop, ignore)

    pane = Container("PaneControl", children=[_Control("EditControl", value="child")])
    perform = _agent(monkeypatch, _window(pane))
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    assert answer["window"] is None and answer["fields"] == []
    assert pane.content_reads == 0


def test_nonvalue_structural_permission_never_reads_a_toggle_value(monkeypatch):
    calls = []
    button = _Control("ButtonControl", name="Toggle", toggle=1)
    button.GetTogglePattern = lambda: calls.append("toggle")
    perform = _agent(monkeypatch, _window(button))
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    assert answer["window"] is None and answer["fields"] == []
    assert calls == []


def test_a_value_container_does_not_hide_its_descendant_fields(monkeypatch):
    child = _Control("EditControl", value="actual field", bounds=(20, 44, 500, 70))
    document = _Control(
        "DocumentControl", value="summary", bounds=(0, 30, 1024, 720), children=[child]
    )
    perform = _agent(monkeypatch, _window(document))
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    assert [field["text"] for field in answer["fields"]] == ["summary", "actual field"]
    assert [field["kind"] for field in answer["fields"]] == ["value", "edit"]


def test_a_depth_limited_form_walk_is_incomplete(monkeypatch):
    import openadapt_flow.backends.win_agent.server as agent_server

    monkeypatch.setattr(agent_server, "_MAX_UIA_DEPTH", 1)
    child = _Control("EditControl", value="unseen field")
    pane = _Control("PaneControl", children=[child])
    perform = _agent(monkeypatch, _window(pane))
    assert perform("window-form-fields", {"hwnd": 7, "pid": 10})["window"] is None


@pytest.mark.parametrize("control_type", ["EditControl", "DocumentControl"])
@pytest.mark.parametrize(
    "value,password",
    [("", False), ("", True), ("redacted", True), ("value", None)],
    ids=["empty", "empty-password", "redacted-password", "password-status-unknown"],
)
def test_an_empty_or_redacted_value_never_hides_the_visible_field(
    monkeypatch, control_type, value, password
):
    control = _Control(
        control_type, value=value, password=password, bounds=(20, 44, 500, 70)
    )
    perform = _agent(monkeypatch, _window(control))
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    if password is False:
        assert answer["window"] is not None
        assert answer["fields"][0]["text"] == ""
        assert valid_value_proof("", answer["fields"][0]["value_proof"])
    else:
        assert answer["window"] is None
        assert answer["fields"] == []


def test_an_unreadable_title_never_hides_the_title_bar(monkeypatch):
    window = _window(_Control("TitleBarControl", bounds=(0, 0, 1024, 30)))
    window.Name = ""
    perform = _agent(monkeypatch, window)
    assert perform("window-form-fields", {"hwnd": 7, "pid": 10})["fields"] == []


def test_a_password_status_that_appears_between_reads_refuses(monkeypatch):
    import openadapt_flow.backends.win_agent.native_value as native

    class Turns(_Control):
        def GetValuePattern(self):
            # After the first read, the provider starts reporting a password.
            self.IsPassword = True
            return SimpleNamespace(Value="Neil", IsReadOnly=True)

    cell = Turns("DataItemControl", value="Neil")
    cell.NativeWindowHandle = 0
    _agent(monkeypatch, _window(cell))
    observed = native.observe_uia_only_value(cell, identity=lambda: "scope")
    assert observed.value is None
    assert observed.reason == "password_or_password_status_unavailable"


def test_a_failed_handle_read_never_makes_a_control_windowless(monkeypatch):
    # uiautomation's NativeWindowHandle answers 0 when the COM read fails.
    # The agent reads the raw element instead, so a windowed control whose
    # handle it cannot read still owes a full proof.
    import openadapt_flow.backends.win_agent.native_value as native

    class Element:
        def __init__(self, raw):
            self.raw = raw

        @property
        def CurrentNativeWindowHandle(self):  # noqa: N802 - UIA naming
            if isinstance(self.raw, Exception):
                raise self.raw
            return self.raw

    cell = _windowless("DataItemControl", "Neil", bounds=(20, 140, 220, 180))
    for raw, windowless in (
        (None, True),
        (0, True),
        (OSError("COM"), False),
        (5, False),
    ):
        cell.Element = Element(raw)
        assert native.has_no_native_window(cell) is windowless
    cell.Element = Element(OSError("COM"))
    # It takes the strict path, which has no proof for it, and refuses.
    assert _refusal(monkeypatch, cell) in {
        "bound_identity_unavailable",
        "native_identity_unavailable",
    }


def _no_runtime(*controls):
    """WinForms gives DataGridView rows, cells and headers no RuntimeId."""
    for control in controls:
        control.GetRuntimeId = lambda: ()


def _structural_grid(cell):
    row = _Control(
        "CustomControl", bounds=(20, 140, 620, 180), selected=True, children=[cell]
    )
    row.NativeWindowHandle = 0
    grid = _Control("TableControl", bounds=(20, 60, 630, 280), children=[row])
    _no_runtime(row, cell)
    return grid, row


def test_a_grid_cell_without_a_runtime_id_binds_by_its_path_under_the_grid(
    monkeypatch,
):
    window, headers, cells, title = _census_window()
    grid = window._children[2]
    _no_runtime(*headers, *cells, *grid._children)
    perform = _agent(monkeypatch, window)
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    assert answer["refusal"] is None
    kinds = [(f["kind"], f["text"]) for f in answer["fields"]]
    assert [text for kind, text in kinds if kind == "uia_only_structural"] == [
        "first",
        "last",
        "dob",
        "Neil",
        "Sorenson",
        "1984-03-12",
    ]
    # The title bar has a RuntimeId and keeps the RuntimeId binding.
    assert ("uia_only_unverified", "Patient Notes - Benchmark Harness") in kinds
    frame = io.BytesIO()
    Image.new("RGB", SIZE, "white").save(frame, format="PNG")
    state = window_fields_state(
        SimpleNamespace(ocr=lambda _png: []),
        frame.getvalue(),
        {"bounds": (0, 0, 1024, 720), "fields": answer["fields"]},
    )
    assert state is not None and state[0] == "window_fields_uia_only_structural"


def test_a_path_with_no_runtime_id_up_to_the_window_refuses(monkeypatch):
    cell = _windowless("DataItemControl", "Neil", bounds=(20, 140, 220, 180))
    grid, row = _structural_grid(cell)
    _no_runtime(grid)
    assert _refusal(monkeypatch, grid) == "bound_identity_unavailable"


def test_bounds_that_change_between_the_two_reads_refuse(monkeypatch):
    class Scrolls(_Control):
        reads = 0

        def GetValuePattern(self):
            self.reads += 1
            if self.reads == 2:
                # The grid scrolled: the row moved between the two reads.
                row.BoundingRectangle = _Rect(20, 180, 620, 220)
            return SimpleNamespace(Value="Neil", IsReadOnly=True)

    cell = Scrolls("DataItemControl", bounds=(20, 140, 220, 180), value="Neil")
    cell.NativeWindowHandle = 0
    grid, row = _structural_grid(cell)
    assert _refusal(monkeypatch, grid) == "value_identity_changed"


def test_two_structural_reads_that_disagree_refuse(monkeypatch):
    class Flicker(_Control):
        reads = 0

        def GetValuePattern(self):
            self.reads += 1
            value = "Neil" if self.reads == 1 else "Neil Sorenson"
            return SimpleNamespace(Value=value, IsReadOnly=True)

    cell = Flicker("DataItemControl", bounds=(20, 140, 220, 180), value="Neil")
    cell.NativeWindowHandle = 0
    grid, _row = _structural_grid(cell)
    assert _refusal(monkeypatch, grid) == "value_observation_changed"


@pytest.mark.parametrize(
    "password",
    [True, _UNSUPPORTED_PROPERTY, None],
    ids=["password", "status-unsupported", "status-missing"],
)
def test_a_structural_password_or_unknown_status_cell_refuses(monkeypatch, password):
    class Unread(_Control):
        def GetValuePattern(self):
            raise AssertionError("no value read on a sensitive control")

    cell = Unread(
        "DataItemControl", bounds=(20, 140, 220, 180), value="x", password=password
    )
    cell.NativeWindowHandle = 0
    cell.read_only = True
    grid, _row = _structural_grid(cell)
    assert _refusal(monkeypatch, grid) in {
        "visibility_unknown",
        "password_or_password_status_unavailable",
    }


def test_an_unreadable_runtime_id_never_falls_back_to_the_path(monkeypatch):
    cell = _windowless("DataItemControl", "Neil", bounds=(20, 140, 220, 180))
    grid, _row = _structural_grid(cell)

    def unreadable():
        raise OSError("provider failed")

    cell.GetRuntimeId = unreadable
    assert _refusal(monkeypatch, grid) == "value_identity_unavailable"


def test_a_runtime_id_that_disappears_mid_read_refuses(monkeypatch):
    # A control read with its RuntimeId keeps needing it: if the provider
    # stops giving one between the reads, the read refuses.
    class Loses(_Control):
        reads = 0

        def GetValuePattern(self):
            self.reads += 1
            if self.reads == 2:
                self.GetRuntimeId = lambda: ()
            return SimpleNamespace(Value="Neil", IsReadOnly=True)

    cell = Loses("DataItemControl", bounds=(20, 140, 220, 180), value="Neil")
    cell.NativeWindowHandle = 0
    assert _refusal(monkeypatch, cell) in {
        "value_identity_changed",
        "windowless_identity_unavailable",
    }


def test_a_structural_value_is_never_a_proof_or_read_back(monkeypatch):
    import openadapt_flow.backends.win_agent.native_value as native
    from openadapt_flow.approval_mode.window_fields import (
        valid_form_field,
        valid_value_observation,
    )

    cell = _windowless("DataItemControl", "Neil", bounds=(20, 140, 220, 180))
    cell.AutomationId = "cell"
    grid, _row = _structural_grid(cell)
    window = _window(grid)
    perform = _agent(monkeypatch, window)
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    field = next(f for f in answer["fields"] if f["kind"] == "uia_only_structural")
    assert field["value_proof"] is None and field["value_identity"] is None
    assert not valid_value_proof(field["text"], field["value_proof"])
    assert not valid_value_observation(field["text"], field["value_proof"], None)
    assert not valid_form_field({**field, "value_proof": _proof("Neil")})
    observed = native.observe_uia_only_value(
        cell, identity=lambda: "scope", structural=True
    )
    assert observed.value == "Neil" and not observed.complete and observed.proof is None
    assert not native.observe_complete_value(cell, identity=lambda: "scope").complete
    sys.modules["uiautomation"].GetRootControl = lambda: window
    assert not perform("read", {"locator": {"automation_id": "cell"}}).get("complete")


def test_the_three_window_read_kinds_never_compare_equal():
    frame = io.BytesIO()
    Image.new("RGB", SIZE, "white").save(frame, format="PNG")
    no_words = SimpleNamespace(ocr=lambda _png: [])
    base = {
        "rect": [20, 140, 200, 40],
        "text": "Neil",
        "state": None,
        "value_proof": None,
        "value_identity": None,
    }
    states = [
        window_fields_state(
            no_words,
            frame.getvalue(),
            {"bounds": (0, 0, 1024, 720), "fields": [field]},
        )
        for field in (
            {**base, "kind": "uia_only_structural"},
            {**base, "kind": "uia_only_unverified"},
            {
                **base,
                "kind": "edit",
                "value_proof": _proof("Neil"),
                "value_identity": "a" * 64,
            },
        )
    ]
    assert [state[0] for state in states] == [
        "window_fields_uia_only_structural",
        "window_fields_uia_only_unverified",
        "window_fields",
    ]
    assert len({state[1] for state in states}) == 3


@pytest.mark.parametrize("control_type", ["HeaderControl", "TitleBarControl"])
def test_a_control_class_without_get_value_pattern_reads_through_get_pattern(
    monkeypatch, control_type
):
    # uiautomation's HeaderControl and TitleBarControl have no
    # GetValuePattern; the generic GetPattern(ValuePattern) reads them.
    import openadapt_flow.backends.win_agent.native_value as native

    class Generic(_Control):
        GetValuePattern = None  # type: ignore[assignment]

        def GetPattern(self, pattern_id):
            assert pattern_id == native.VALUE_PATTERN_ID
            return SimpleNamespace(Value=self._value, IsReadOnly=True)

    control = Generic(control_type, bounds=(20, 140, 220, 180), value="first")
    control.NativeWindowHandle = 0
    perform = _agent(monkeypatch, _window(control))
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    assert [(f["kind"], f["text"]) for f in answer["fields"]] == [
        ("uia_only_unverified", "first")
    ]


def test_an_editable_grid_cell_binds_as_digest_only_evidence(monkeypatch):
    # WinForms reports a read-only DataGridView's cells as editable
    # (ValuePattern.IsReadOnly False). A windowless grid cell under a grid
    # with a RuntimeId still enters the digest, unmasked and never complete.
    cell = _windowless(
        "DataItemControl", "Neil", read_only=False, bounds=(20, 140, 220, 180)
    )
    grid, _row = _structural_grid(cell)
    perform = _agent(monkeypatch, _window(grid))
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    assert [(f["kind"], f["text"]) for f in answer["fields"]] == [
        ("state", ""),
        ("uia_only_structural", "Neil"),
    ]


@pytest.mark.parametrize("control_type", ["EditControl", "DocumentControl"])
def test_an_editable_windowless_text_box_in_a_grid_still_needs_a_complete_read(
    monkeypatch, control_type
):
    box = _windowless(control_type, "Neil", read_only=False, bounds=(20, 140, 220, 180))
    grid, _row = _structural_grid(box)
    assert _refusal(monkeypatch, grid) == "value_not_read_only"


def test_an_editable_cell_outside_a_grid_list_or_table_refuses(monkeypatch):
    cell = _windowless(
        "DataItemControl", "Neil", read_only=False, bounds=(20, 140, 220, 180)
    )
    _row_grid, row = _structural_grid(cell)
    pane = _Control("PaneControl", bounds=(20, 60, 630, 280), children=[row])
    assert _refusal(monkeypatch, pane) == "value_not_read_only"


def test_a_cell_whose_read_only_flag_flips_between_reads_refuses(monkeypatch):
    class Flips(_Control):
        reads = 0

        def GetValuePattern(self):
            self.reads += 1
            return SimpleNamespace(Value="Neil", IsReadOnly=self.reads == 1)

    cell = Flips("DataItemControl", bounds=(20, 140, 220, 180), value="Neil")
    cell.NativeWindowHandle = 0
    grid, _row = _structural_grid(cell)
    assert _refusal(monkeypatch, grid) == "value_readability_changed"


def test_an_editable_title_bar_of_the_window_binds(monkeypatch):
    title = _windowless(
        "TitleBarControl", "Patient Notes", read_only=False, bounds=(0, 0, 1024, 30)
    )
    perform = _agent(monkeypatch, _window(title))
    answer = perform("window-form-fields", {"hwnd": 7, "pid": 10})
    assert [(f["kind"], f["text"]) for f in answer["fields"]] == [
        ("uia_only_unverified", "Patient Notes")
    ]


def test_every_windowless_probe_maps_a_provider_error_to_its_refusal(monkeypatch):
    # Each windowless read goes through one probe; a provider error is
    # NOT_CHECKED, and every caller turns it into the refusal it returned
    # before (None, not windowless, not in scope, a fixed reason).
    import openadapt_flow.backends.win_agent.native_value as native
    from openadapt_flow.backends.win_agent import server

    def boom(*_args, **_kwargs):
        raise OSError("COM")

    assert native.probe(boom) is native.NOT_CHECKED
    assert server._probe(boom) is server.NOT_CHECKED
    assert native.probe(lambda: 0) == 0 and server._probe(lambda: ()) == ()

    cell = _windowless("DataItemControl", "Neil", bounds=(20, 140, 220, 180))
    cell.AutomationId = "cell"
    window = _window(cell)
    _agent(monkeypatch, window)

    # Read failures: an unreadable RuntimeId is never the empty one.
    broken = SimpleNamespace(GetRuntimeId=boom, GetChildren=boom, GetParentControl=boom)
    assert server._raw_runtime(broken) is None
    assert server._child_index(broken, cell, SimpleNamespace()) is None
    same_raises = SimpleNamespace(ControlsAreSame=boom)
    assert server._child_index(window, cell, same_raises) is None

    # An unknown scope keeps read-only required.
    orphan = _windowless("DataItemControl", "Neil", bounds=(20, 140, 220, 180))
    orphan.GetParentControl = boom
    assert server._windowless_cell_in_scope(orphan, window, True) is False
    title = _windowless("TitleBarControl", "Notes", bounds=(0, 0, 640, 30))
    title.GetParentControl = boom
    assert server._windowless_cell_in_scope(title, window, False) is False

    # A scope that cannot be read is never a binding.
    hwnd = window.NativeWindowHandle
    assert server._form_windowless_path(cell, window, hwnd, boom, None) is None
    assert server._form_windowless_identity(cell, window, hwnd, boom) is None

    # A provider error mid-read is a fixed reason, never a value.
    cell.GetValuePattern = boom
    failed = native.observe_uia_only_value(cell, identity=lambda: "scope")
    assert failed.value is None
    assert failed.reason == "value_observation_unavailable"
    assert native.observe_uia_only_value(cell, identity=boom).reason == (
        "value_observation_unavailable"
    )
