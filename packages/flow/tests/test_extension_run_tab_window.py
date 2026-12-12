"""The Co-Pilot run's tab, and the page the side panel reads, stay in its window.

background.js runs in Node against the fake ``chrome`` of
``test_extension_recording_scope``. Only a tab in the side panel's own window
whose URL Chrome confirms as http(s) is ever used: never an active tab of
another window, and never a tab with no URL, an empty URL or a browser page.
"""

from __future__ import annotations

from tests.test_extension_recording_scope import (
    OTHER_WINDOW_WEB_TAB,
    RUNNING,
    SIDE_PANEL,
    _run,
    _sync,
)

# Window 1 shows the side panel on a browser page, window 3 a tab Chrome does
# not name, window 4 a tab with an empty URL; window 5 has no tabs.
NON_WEB_TABS = [
    {"id": 10, "windowId": 1, "active": True, "url": "chrome://newtab/"},
    {"id": 11, "windowId": 3, "active": True},
    {"id": 12, "windowId": 4, "active": True, "url": ""},
]


def _send(msg: dict) -> dict:
    return {"op": "send", "msg": msg, "sender": SIDE_PANEL}


def test_a_window_with_no_web_tab_leaves_the_run_unbound() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 2,
            "hostState": RUNNING,
            "tabs": NON_WEB_TABS + [OTHER_WINDOW_WEB_TAB],
            "steps": [
                _sync(windowId=1),
                _sync(windowId=3),
                _sync(windowId=4),
                _sync(windowId=5),
                {"op": "evidence", "tabId": 20},
            ],
        }
    )
    *syncs, probe = out["results"]
    for sync in syncs:
        assert sync["activeRunTabId"] is None
        assert sync["reply"]["ok"] is True
        # The side panel is told the run has no tab.
        assert sync["reply"]["runTabUnbound"] is True
    assert probe["captured"] is False
    lookups = [q for q in out["queries"] if q.get("active")]
    assert lookups and all(q.get("windowId") in (1, 3, 4, 5) for q in lookups)
    assert not any(
        m["type"] == "SET_RUN_ACTIVE" and m["active"] for m in out["tabMessages"]
    )


def test_captions_go_only_to_tabs_on_a_confirmed_web_page() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": NON_WEB_TABS + [OTHER_WINDOW_WEB_TAB],
            "steps": [_sync(windowId=1)],
        }
    )
    reached = {
        m["tabId"]
        for m in out["tabMessages"]
        if m["type"] == "COPILOT_APPLY_HIGHLIGHTS"
    }
    assert reached == {20}


def test_a_bound_run_is_not_reported_unbound() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 2,
            "hostState": RUNNING,
            "tabs": [
                {
                    "id": 10,
                    "windowId": 1,
                    "active": True,
                    "url": "https://emr.example.com/chart",
                },
                OTHER_WINDOW_WEB_TAB,
            ],
            "steps": [_sync(windowId=1)],
        }
    )
    (sync,) = out["results"]
    assert sync["activeRunTabId"] == 10
    assert sync["reply"]["runTabUnbound"] is False


def test_active_tab_and_inspect_never_reach_another_window() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 2,
            "tabs": NON_WEB_TABS + [OTHER_WINDOW_WEB_TAB],
            "steps": [
                _send({"type": "COPILOT_GET_ACTIVE_TAB", "windowId": 1}),
                _send({"type": "COPILOT_GET_ACTIVE_TAB", "windowId": 3}),
                _send({"type": "COPILOT_GET_ACTIVE_TAB", "windowId": 5}),
                _send({"type": "COPILOT_GET_ACTIVE_TAB"}),
                _send({"type": "COPILOT_INSPECT_PAGE", "windowId": 1}),
                _send({"type": "COPILOT_INSPECT_PAGE"}),
                _send({"type": "COPILOT_GET_ACTIVE_TAB", "windowId": 2}),
            ],
        }
    )
    r = out["results"]
    for step in r[:4]:
        assert step["reply"]["tabId"] is None
        assert step["reply"]["isWebPage"] is False
    for step in r[4:6]:
        assert step["reply"] == {"ok": False, "error": "no_web_page"}
    assert not any(m["type"] == "COPILOT_INSPECT_PAGE" for m in out["tabMessages"])
    # The window's own web tab is still found.
    assert r[6]["reply"]["tabId"] == 20
    assert r[6]["reply"]["hostname"] == OTHER_WINDOW_WEB_TAB["url"].split("/")[2]
    # Every lookup named a window; none asked for all windows.
    lookups = [q for q in out["queries"] if q.get("active")]
    assert lookups and all("windowId" in q for q in lookups)


def test_a_run_whose_tab_closed_is_not_reported_unbound() -> None:
    # The run never rebinds after its tab closes, so the side panel is not
    # told to open the form again.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [
                {
                    "id": 10,
                    "windowId": 1,
                    "active": True,
                    "url": "https://emr.example.com/chart",
                },
            ],
            "steps": [
                _sync(windowId=1),
                {"op": "close", "tabId": 10},
                _sync(windowId=1),
            ],
        }
    )
    bound, _close, after = out["results"]
    assert bound["activeRunTabId"] == 10
    assert after["activeRunTabId"] is None
    assert after["reply"]["runTabUnbound"] is False
