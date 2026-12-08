"""Which tab a recording captures, and when that scope ends.

These run background.js in Node against a fake ``chrome`` with real-shaped
tabs and windows. They cover the side panel's Start (no tab id given) and the
end of capture for popups whose owner has gone.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

EXT_DIR = Path(__file__).resolve().parents[1] / "chrome_extension"
SIDE_PANEL = {"url": "chrome-extension://testext/sidepanel.html"}

HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const [bgPath, scenarioJson] = process.argv.slice(1);
const scenario = JSON.parse(scenarioJson);

const listeners = { onMessage: [], tabsCreated: [], tabsRemoved: [] };
let tabs = scenario.tabs.slice();
let lastFocusedWindowId = scenario.lastFocusedWindowId;
let hostState = scenario.hostState || null;
let hostFails = false;
// chrome.storage.session survives a worker restart: a scenario may start from
// the store a previous worker left behind, read back after a delay.
const sessionStore = Object.assign({}, scenario.sessionStore || {});
const delivered = [];
const tabMessages = [];
const queries = [];

function makePort() {
  const msgListeners = [];
  return {
    onMessage: { addListener: (fn) => msgListeners.push(fn) },
    onDisconnect: { addListener: () => {} },
    disconnect: () => {},
    postMessage(msg) {
      if (msg.type === 'EXTENSION_EVIDENCE') {
        delivered.push(msg.evidence);
        return;
      }
      if (msg.type === 'COPILOT_GET_STATE') {
        const reply = hostFails
          ? { request_id: msg.request_id, type: 'COPILOT_STATE', ok: false, error: 'host_unreachable' }
          : { request_id: msg.request_id, type: 'COPILOT_STATE', ok: true, state: hostState };
        setTimeout(() => msgListeners.forEach((fn) => fn(reply)), 0);
      }
    },
  };
}

const chromeMock = {
  runtime: {
    lastError: null,
    getURL: (p) => 'chrome-extension://testext/' + p,
    onMessage: { addListener: (fn) => listeners.onMessage.push(fn) },
    onInstalled: { addListener: () => {} },
    connectNative: () => makePort(),
  },
  action: {
    onClicked: { addListener: () => {} },
    setBadgeText: () => {},
    setBadgeBackgroundColor: () => {},
    setTitle: () => {},
  },
  sidePanel: { setPanelBehavior: () => Promise.resolve() },
  storage: {
    session: {
      get: (keys) => {
        const out = {};
        for (const k of keys) if (k in sessionStore) out[k] = JSON.parse(JSON.stringify(sessionStore[k]));
        if (!scenario.storageGetDelayMs) return Promise.resolve(out);
        return new Promise((r) => setTimeout(() => r(out), scenario.storageGetDelayMs));
      },
      set: (obj) => {
        Object.assign(sessionStore, JSON.parse(JSON.stringify(obj)));
        return Promise.resolve();
      },
    },
  },
  tabs: {
    onCreated: { addListener: (fn) => listeners.tabsCreated.push(fn) },
    onUpdated: { addListener: () => {} },
    onRemoved: { addListener: (fn) => listeners.tabsRemoved.push(fn) },
    query(q, cb) {
      queries.push(q);
      let out = tabs.slice();
      if (q.active) out = out.filter((t) => t.active);
      if (Number.isInteger(q.windowId)) out = out.filter((t) => t.windowId === q.windowId);
      if (q.lastFocusedWindow) out = out.filter((t) => t.windowId === lastFocusedWindowId);
      cb(out);
    },
    get: (id) => {
      const found = tabs.find((t) => t.id === id) || null;
      if (!scenario.tabsGetDelayMs) return Promise.resolve(found);
      return new Promise((r) => setTimeout(() => r(found), scenario.tabsGetDelayMs));
    },
    update: () => Promise.resolve(),
    sendMessage: (tabId, msg, cb) => {
      tabMessages.push({
        tabId, type: msg.type, active: msg.active,
        highlights: Array.isArray(msg.highlights) ? msg.highlights.length : null,
      });
      if (cb) cb();
    },
  },
  windows: {
    onRemoved: { addListener: () => {} },
    onFocusChanged: { addListener: () => {} },
    update: () => Promise.resolve(),
  },
  webRequest: {
    onBeforeRequest: { addListener: () => {} },
    onBeforeSendHeaders: { addListener: () => {} },
    onCompleted: { addListener: () => {} },
    onErrorOccurred: { addListener: () => {} },
  },
};
const ctx = vm.createContext({
  chrome: chromeMock, globalThis: {}, importScripts: () => {},
  URL, Date, Map, Set, Promise, setTimeout, clearTimeout,
});
ctx.globalThis = ctx;
vm.runInContext(fs.readFileSync(bgPath, 'utf8'), ctx);
const api = ctx.__openadaptExtensionBackground;

function send(msg, sender) {
  return new Promise((resolve) => listeners.onMessage[0](msg, sender, resolve));
}
const tick = () => new Promise((r) => setTimeout(r, 5));

async function evidence(tabId, frameId) {
  const n = delivered.length;
  const reply = await send(
    { type: 'EXTENSION_EVIDENCE', evidence: { kind: 'probe', tab: tabId } },
    { tab: { id: tabId }, frameId: frameId || 0 }
  );
  return { captured: delivered.length > n, active: reply.active };
}

(async () => {
  const results = [];
  for (const step of scenario.steps) {
    const r = { op: step.op };
    const messagesBefore = tabMessages.length;
    if (step.op === 'send') r.reply = await send(step.msg, step.sender);
    else if (step.op === 'sendAll') {
      // Messages sent back to back, before any reply arrives.
      r.replies = await Promise.all(step.msgs.map((m) => send(m, step.sender)));
    }
    else if (step.op === 'evidence') Object.assign(r, await evidence(step.tabId, step.frameId));
    else if (step.op === 'open') {
      const tab = Object.assign({ active: true }, step.tab);
      tabs.push(tab);
      listeners.tabsCreated.forEach((fn) => fn(tab));
      if (step.wait !== false) await tick();
    } else if (step.op === 'close') {
      tabs = tabs.filter((t) => t.id !== step.tabId);
      listeners.tabsRemoved.forEach((fn) => fn(step.tabId, {}));
      await tick();
    } else if (step.op === 'host') hostState = step.state;
    else if (step.op === 'hostFails') hostFails = step.fails;
    else if (step.op === 'activate') {
      const target = tabs.find((t) => t.id === step.tabId);
      tabs = tabs.map((t) => (t.windowId === target.windowId ? Object.assign({}, t, { active: t.id === step.tabId }) : t));
    }
    else if (step.op === 'tick') await tick();
    else if (step.op === 'sleep') await new Promise((r) => setTimeout(r, step.ms));
    r.recording = api.recording;
    r.recordingTabId = api.recordingTabId;
    r.activeRunTabId = api.activeRunTabId;
    r.popups = api.trackedPopups.map((p) => p.childTabId);
    const highlightMessages = tabMessages
      .slice(messagesBefore)
      .filter((m) => m.type === 'COPILOT_APPLY_HIGHLIGHTS');
    r.highlightedTabs = highlightMessages.filter((m) => m.highlights > 0).map((m) => m.tabId);
    r.clearedTabs = highlightMessages.filter((m) => m.highlights === 0).map((m) => m.tabId);
    results.push(r);
  }
  await tick();
  console.log(JSON.stringify({ results, queries, tabMessages, sessionStore }));
})();
"""


def _run(scenario: dict) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    proc = subprocess.run(
        [node, "-e", HARNESS, str(EXT_DIR / "background.js"), json.dumps(scenario)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _start(window_id: int | None = None) -> dict:
    msg: dict = {"type": "SET_RECORDING", "active": True}
    if window_id is not None:
        msg["windowId"] = window_id
    return {"op": "send", "msg": msg, "sender": SIDE_PANEL}


# Window 1 shows the side panel. Window 2 holds an unrelated signed-in site.
OTHER_WINDOW_WEB_TAB = {
    "id": 20,
    "windowId": 2,
    "active": True,
    "url": "https://mail.example.org/inbox",
}


def test_start_refuses_a_non_web_tab_even_with_a_web_tab_in_another_window() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [
                {"id": 10, "windowId": 1, "active": True, "url": "chrome://newtab/"},
                OTHER_WINDOW_WEB_TAB,
            ],
            "steps": [_start(window_id=1), {"op": "evidence", "tabId": 20}],
        }
    )
    start, probe = out["results"]
    assert start["reply"]["ok"] is False
    assert start["reply"]["error"] == "recording_needs_web_page"
    assert start["recording"] is False and start["recordingTabId"] is None
    assert probe["captured"] is False
    # Every lookup stayed inside the side panel's window.
    assert out["queries"] and all(q.get("windowId") == 1 for q in out["queries"])
    assert not any(
        m["type"] == "SET_RECORDING" and m["active"] for m in out["tabMessages"]
    )


def test_start_without_a_window_id_never_falls_back_to_other_windows() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [
                {"id": 10, "windowId": 1, "active": True, "url": "about:blank"},
                OTHER_WINDOW_WEB_TAB,
            ],
            "steps": [_start(), {"op": "evidence", "tabId": 20}],
        }
    )
    start, probe = out["results"]
    assert start["reply"]["ok"] is False
    assert start["reply"]["error"] == "recording_needs_window"
    assert start["recording"] is False and start["recordingTabId"] is None
    assert probe["captured"] is False
    # Refused outright: no window was guessed, so no tab was even looked up.
    assert out["queries"] == []


def test_start_refuses_a_window_with_no_tabs() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [OTHER_WINDOW_WEB_TAB],
            "steps": [_start(window_id=1)],
        }
    )
    (start,) = out["results"]
    assert start["reply"]["ok"] is False
    assert start["recording"] is False


def test_start_refuses_a_tab_whose_url_is_unknown() -> None:
    # A tab with no readable URL may be a chrome:// page or one about to
    # navigate. Recording it would arm capture for wherever it goes next.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [{"id": 10, "windowId": 1, "active": True}],
            "steps": [_start(window_id=1)],
        }
    )
    (start,) = out["results"]
    assert start["reply"]["ok"] is False
    assert start["recording"] is False


def test_start_binds_the_web_tab_of_its_own_window() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 2,
            "tabs": [
                {
                    "id": 10,
                    "windowId": 1,
                    "active": True,
                    "url": "https://emr.example.com/chart",
                },
                OTHER_WINDOW_WEB_TAB,
            ],
            "steps": [
                _start(window_id=1),
                {"op": "evidence", "tabId": 10},
                {"op": "evidence", "tabId": 20},
            ],
        }
    )
    start, own, other = out["results"]
    assert start["reply"] == {"ok": True, "active": True, "tabId": 10}
    assert own["captured"] is True
    assert other["captured"] is False


def test_closing_the_recorded_tab_revokes_its_popups() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [
                {
                    "id": 10,
                    "windowId": 1,
                    "active": True,
                    "url": "https://emr.example.com/",
                }
            ],
            "steps": [
                _start(window_id=1),
                {
                    "op": "open",
                    "tab": {
                        "id": 11,
                        "windowId": 3,
                        "openerTabId": 10,
                        "url": "https://sso.example.com/login",
                    },
                },
                {
                    "op": "open",
                    "tab": {
                        "id": 12,
                        "windowId": 3,
                        "openerTabId": 11,
                        "url": "https://sso.example.com/mfa",
                    },
                },
                {"op": "evidence", "tabId": 12},
                {"op": "close", "tabId": 10},
                {"op": "evidence", "tabId": 11},
                {"op": "evidence", "tabId": 12},
            ],
        }
    )
    _, opened, nested, before, closed, child, grandchild = out["results"]
    assert opened["popups"] == [11] and nested["popups"] == [11, 12]
    assert before["captured"] is True
    assert closed["recording"] is True and closed["recordingTabId"] is None
    assert closed["popups"] == []
    assert child["captured"] is False and grandchild["captured"] is False
    # Each revoked popup is told to stop, so its listeners and run observer
    # detach in the page too (the browser test checks the page goes quiet).
    for tab_id in (11, 12):
        stops = {
            m["type"]
            for m in out["tabMessages"]
            if m["tabId"] == tab_id and m.get("active") is False
        }
        assert stops == {"SET_RECORDING", "SET_RUN_ACTIVE"}, tab_id
    assert not any(
        m["tabId"] == 10 and m.get("active") is False for m in out["tabMessages"]
    )


def test_tabs_opened_by_an_out_of_scope_tab_are_not_tracked() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [
                {
                    "id": 10,
                    "windowId": 1,
                    "active": True,
                    "url": "https://emr.example.com/",
                },
                OTHER_WINDOW_WEB_TAB,
            ],
            "steps": [
                _start(window_id=1),
                {
                    "op": "open",
                    "tab": {
                        "id": 21,
                        "windowId": 2,
                        "openerTabId": 20,
                        "url": "https://mail.example.org/msg",
                    },
                },
                {"op": "evidence", "tabId": 21},
            ],
        }
    )
    _, opened, probe = out["results"]
    assert opened["popups"] == []
    assert probe["captured"] is False


def test_run_end_during_a_recording_revokes_the_run_tab_and_its_popups() -> None:
    running = {"run_id": "run-1", "outcome": None, "halts": []}
    done = {"run_id": "run-1", "outcome": "verified_done", "halts": []}
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": running,
            "tabs": [
                {
                    "id": 10,
                    "windowId": 1,
                    "active": True,
                    "url": "https://emr.example.com/",
                },
                {
                    "id": 30,
                    "windowId": 4,
                    "active": True,
                    "url": "https://billing.example.com/",
                },
            ],
            "steps": [
                _start(window_id=1),
                {
                    "op": "send",
                    "msg": {"type": "COPILOT_SYNC_STATE", "tabId": 30},
                    "sender": SIDE_PANEL,
                },
                {
                    "op": "open",
                    "tab": {
                        "id": 31,
                        "windowId": 4,
                        "openerTabId": 30,
                        "url": "https://billing.example.com/popup",
                    },
                },
                {"op": "evidence", "tabId": 30},
                {"op": "evidence", "tabId": 31},
                {"op": "host", "state": done},
                {
                    "op": "send",
                    "msg": {"type": "COPILOT_SYNC_STATE"},
                    "sender": SIDE_PANEL,
                },
                {"op": "evidence", "tabId": 30},
                {"op": "evidence", "tabId": 31},
                {"op": "evidence", "tabId": 10},
            ],
        }
    )
    r = out["results"]
    assert r[1]["activeRunTabId"] == 30 and r[2]["popups"] == [31]
    assert r[3]["captured"] is True and r[4]["captured"] is True
    ended = r[6]
    assert ended["recording"] is True and ended["recordingTabId"] == 10
    assert ended["activeRunTabId"] is None and ended["popups"] == []
    assert r[7]["captured"] is False and r[8]["captured"] is False
    assert r[9]["captured"] is True
    # The former run tab and its popup are told to stop in the page as well;
    # the recording's own tab is not.
    stops = {
        (m["tabId"], m["type"]) for m in out["tabMessages"] if m.get("active") is False
    }
    for tab_id in (30, 31):
        assert {(tab_id, "SET_RECORDING"), (tab_id, "SET_RUN_ACTIVE")} <= stops
    assert not any(tab_id == 10 for tab_id, _ in stops)


def test_stopping_the_recording_revokes_its_popups() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [
                {
                    "id": 10,
                    "windowId": 1,
                    "active": True,
                    "url": "https://emr.example.com/",
                }
            ],
            "steps": [
                _start(window_id=1),
                {
                    "op": "open",
                    "tab": {
                        "id": 11,
                        "windowId": 3,
                        "openerTabId": 10,
                        "url": "https://sso.example.com/login",
                    },
                },
                {
                    "op": "send",
                    "msg": {"type": "SET_RECORDING", "active": False},
                    "sender": SIDE_PANEL,
                },
                _start(window_id=1),
                {"op": "evidence", "tabId": 11},
            ],
        }
    )
    _, opened, stopped, restarted, probe = out["results"]
    assert opened["popups"] == [11]
    assert stopped["popups"] == []
    assert restarted["recordingTabId"] == 10
    assert probe["captured"] is False


def test_highlights_reach_only_the_run_tab_and_its_popups() -> None:
    # Both pages have the field the run highlights. The caption must appear
    # only on the run's own tab and the popup it opened, including after the
    # other tab reloads (CONTENT_READY replays the last highlights).
    running = {
        "run_id": "run-1",
        "outcome": None,
        "halts": [],
        "field_highlights": [
            {
                "dom_selector": "#patient-name",
                "badge_state": "halt",
                "caption": "Check the patient name",
            },
        ],
    }
    done = {
        "run_id": "run-1",
        "outcome": "verified_done",
        "halts": [],
        "field_highlights": [
            {
                "dom_selector": "#patient-name",
                "badge_state": "filled",
                "caption": "Saved",
            },
        ],
    }
    sync = {
        "op": "send",
        "msg": {"type": "COPILOT_SYNC_STATE", "tabId": 30},
        "sender": SIDE_PANEL,
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": running,
            "tabs": [
                {
                    "id": 30,
                    "windowId": 1,
                    "active": True,
                    "url": "https://emr.example.com/",
                },
                {
                    "id": 40,
                    "windowId": 2,
                    "active": True,
                    "url": "https://crm.example.org/",
                },
            ],
            "steps": [
                sync,
                {
                    "op": "open",
                    "tab": {
                        "id": 31,
                        "windowId": 3,
                        "openerTabId": 30,
                        "url": "https://sso.example.com/login",
                    },
                },
                {
                    "op": "send",
                    "msg": {"type": "CONTENT_READY"},
                    "sender": {"tab": {"id": 40}, "frameId": 0},
                },
                {
                    "op": "send",
                    "msg": {"type": "CONTENT_READY"},
                    "sender": {"tab": {"id": 31}, "frameId": 0},
                },
                {
                    "op": "send",
                    "msg": {"type": "SET_RECORDING", "active": True, "windowId": 2},
                    "sender": SIDE_PANEL,
                },
                {
                    "op": "send",
                    "msg": {"type": "COPILOT_SYNC_STATE"},
                    "sender": SIDE_PANEL,
                },
                {
                    "op": "send",
                    "msg": {"type": "CONTENT_READY"},
                    "sender": {"tab": {"id": 40}, "frameId": 0},
                },
                {"op": "host", "state": done},
                {
                    "op": "send",
                    "msg": {"type": "COPILOT_SYNC_STATE"},
                    "sender": SIDE_PANEL,
                },
                {
                    "op": "send",
                    "msg": {"type": "CONTENT_READY"},
                    "sender": {"tab": {"id": 30}, "frameId": 0},
                },
                {
                    "op": "send",
                    "msg": {"type": "CONTENT_READY"},
                    "sender": {"tab": {"id": 31}, "frameId": 0},
                },
                {
                    "op": "send",
                    "msg": {"type": "CONTENT_READY"},
                    "sender": {"tab": {"id": 40}, "frameId": 0},
                },
            ],
        }
    )
    r = out["results"]
    assert r[0]["activeRunTabId"] == 30
    assert r[0]["highlightedTabs"] == [30]
    assert r[0]["clearedTabs"] == [40]  # the other tab gets an empty list only
    assert r[1]["popups"] == [31]
    assert r[2]["highlightedTabs"] == []  # the other tab reloads
    assert r[3]["highlightedTabs"] == [31]  # the run's popup loads
    # A recording on the other tab captures it, but highlights stay with the run.
    assert r[4]["recordingTabId"] == 40
    assert r[5]["highlightedTabs"] == [30, 31]
    assert r[5]["clearedTabs"] == [40]
    assert r[6]["highlightedTabs"] == []
    # After the run ends, its final highlights stay on the tab it ran on only.
    # Its popup and the other tab are cleared, and only the run's tab gets
    # them again when it reloads.
    assert r[8]["activeRunTabId"] is None and r[8]["popups"] == []
    assert r[8]["highlightedTabs"] == [30]
    assert sorted(r[8]["clearedTabs"]) == [31, 40]
    assert r[9]["highlightedTabs"] == [30]
    assert r[10]["highlightedTabs"] == [] and r[11]["highlightedTabs"] == []


def _sync(**extra: object) -> dict:
    return {
        "op": "send",
        "msg": {"type": "COPILOT_SYNC_STATE", **extra},
        "sender": SIDE_PANEL,
    }


RUNNING = {"run_id": "run-1", "outcome": None, "halts": []}


def test_sync_without_a_window_id_binds_no_run_tab() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 2,
            "hostState": RUNNING,
            "tabs": [OTHER_WINDOW_WEB_TAB],
            "steps": [_sync(), {"op": "evidence", "tabId": 20}],
        }
    )
    sync, probe = out["results"]
    assert sync["reply"]["ok"] is True
    assert sync["activeRunTabId"] is None
    assert probe["captured"] is False
    # Only the highlight broadcast lists tabs; no active-tab lookup was made.
    assert not any(q.get("active") for q in out["queries"])


def test_sync_binds_only_a_web_tab_of_its_own_window() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 2,
            "hostState": RUNNING,
            "tabs": [
                {"id": 10, "windowId": 1, "active": True, "url": "chrome://newtab/"},
                {"id": 11, "windowId": 3, "active": True},
                OTHER_WINDOW_WEB_TAB,
            ],
            "steps": [
                _sync(windowId=1),
                _sync(windowId=3),
                {"op": "evidence", "tabId": 20},
            ],
        }
    )
    non_web, unknown_url, probe = out["results"]
    assert non_web["activeRunTabId"] is None
    assert unknown_url["activeRunTabId"] is None
    assert probe["captured"] is False
    lookups = [q for q in out["queries"] if q.get("active")]
    assert lookups and all(q.get("windowId") in (1, 3) for q in lookups)
    assert not any(
        m["type"] == "SET_RUN_ACTIVE" and m["active"] for m in out["tabMessages"]
    )


def test_sync_binds_the_web_tab_of_its_own_window() -> None:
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


def test_a_run_overlapping_a_recording_never_adds_another_windows_tab() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 2,
            "tabs": [
                {
                    "id": 10,
                    "windowId": 1,
                    "active": True,
                    "url": "https://emr.example.com/",
                },
                OTHER_WINDOW_WEB_TAB,
            ],
            "steps": [
                _start(window_id=1),
                {"op": "host", "state": RUNNING},
                _sync(),
                {"op": "evidence", "tabId": 20},
                _sync(windowId=1),
                {"op": "evidence", "tabId": 20},
            ],
        }
    )
    r = out["results"]
    assert r[2]["activeRunTabId"] is None and r[3]["captured"] is False
    assert r[4]["activeRunTabId"] == 10 and r[5]["captured"] is False


# --- The revoked popup's own page goes quiet (real Chromium) ----------------
# background.js runs in a same-origin iframe with its own fake ``chrome``;
# content.js runs in the top page as popup tab 11. Messages cross between
# them as Chrome would carry them, so this checks that the page itself stops
# emitting after revocation, not only that the worker drops what it sends.

_BRIDGE_PAGE = """<!doctype html>
<iframe id="bg"></iframe>
<input id="field" name="memo">
<div id="slot"></div>"""

_BRIDGE_SETUP = r"""
([bgSource, tabs, hostState]) => {
  const POPUP = 11;
  const bgWin = document.getElementById('bg').contentWindow;
  const listeners = { onMessage: [], tabsCreated: [], tabsRemoved: [] };
  let contentListener = null;
  window.__emitted = [];
  window.__delivered = [];
  window.__tabs = tabs.slice();
  window.__hostState = hostState;
  const REPLY = {
    COPILOT_GET_STATE: 'COPILOT_STATE',
    COPILOT_AUTH_PAUSED: 'COPILOT_AUTH_PAUSED_ACK',
    COPILOT_AUTH_RESUMED: 'COPILOT_AUTH_RESUMED_ACK',
  };
  const makePort = () => {
    const fns = [];
    return {
      onMessage: { addListener: (fn) => fns.push(fn) },
      onDisconnect: { addListener: () => {} },
      disconnect: () => {},
      postMessage(msg) {
        if (msg.type === 'EXTENSION_EVIDENCE') { window.__delivered.push(msg.evidence); return; }
        if (msg.request_id === undefined) return;
        const reply = { request_id: msg.request_id, type: REPLY[msg.type] || msg.type,
                        ok: true, state: window.__hostState };
        setTimeout(() => fns.forEach((fn) => fn(reply)), 0);
      },
    };
  };
  const ev = () => ({ addListener: () => {} });
  bgWin.chrome = {
    runtime: {
      lastError: null,
      getURL: (p) => 'chrome-extension://testext/' + p,
      onMessage: { addListener: (fn) => listeners.onMessage.push(fn) },
      onInstalled: ev(),
      connectNative: makePort,
    },
    action: { onClicked: ev(), setBadgeText() {}, setBadgeBackgroundColor() {}, setTitle() {} },
    sidePanel: { setPanelBehavior: () => Promise.resolve() },
    storage: { session: { get: () => Promise.resolve({}), set: () => Promise.resolve() } },
    tabs: {
      onCreated: { addListener: (fn) => listeners.tabsCreated.push(fn) },
      onUpdated: ev(),
      onRemoved: { addListener: (fn) => listeners.tabsRemoved.push(fn) },
      query(q, cb) {
        let out = window.__tabs.slice();
        if (q.active) out = out.filter((t) => t.active);
        if (Number.isInteger(q.windowId)) out = out.filter((t) => t.windowId === q.windowId);
        cb(out);
      },
      get: (id) => Promise.resolve(window.__tabs.find((t) => t.id === id) || null),
      update: () => Promise.resolve(),
      sendMessage(tabId, msg, cb) {
        if (tabId === POPUP && contentListener) contentListener(msg, {}, () => {});
        if (cb) cb();
      },
    },
    windows: { onRemoved: ev(), onFocusChanged: ev(), update: () => Promise.resolve() },
    webRequest: { onBeforeRequest: ev(), onBeforeSendHeaders: ev(), onCompleted: ev(),
                  onErrorOccurred: ev() },
  };
  const script = bgWin.document.createElement('script');
  script.textContent = bgSource;
  bgWin.document.head.appendChild(script);
  const toWorker = (msg, sender) =>
    new Promise((resolve) => {
      const keep = listeners.onMessage[0](msg, sender, resolve);
      if (keep !== true) setTimeout(() => resolve(undefined), 0);
    });
  window.chrome = { runtime: {
    sendMessage(msg, cb) {
      window.__emitted.push(msg.type);
      toWorker(msg, { tab: { id: POPUP }, frameId: 0 }).then((r) => { if (cb) cb(r); });
    },
    onMessage: { addListener: (fn) => { contentListener = fn; } },
  } };
  window.__panel = (msg) =>
    toWorker(msg, { url: 'chrome-extension://testext/sidepanel.html' });
  window.__openTab = (tab) => {
    window.__tabs.push(tab);
    listeners.tabsCreated.forEach((fn) => fn(tab));
  };
  window.__closeTab = (id) => {
    window.__tabs = window.__tabs.filter((t) => t.id !== id);
    listeners.tabsRemoved.forEach((fn) => fn(id, {}));
  };
}
"""

_OWNER_TAB = {
    "id": 10,
    "windowId": 1,
    "active": True,
    "url": "https://emr.example.com/",
}
_POPUP_TAB = {
    "id": 11,
    "windowId": 3,
    "active": True,
    "openerTabId": 10,
    "url": "https://sso.example.com/login",
}


@pytest.fixture
def bridge():
    sync = pytest.importorskip("playwright.sync_api")
    with sync.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"chromium unavailable: {exc}")
        try:
            page = browser.new_page()
            page.set_content(_BRIDGE_PAGE)

            def setup(host_state: dict | None) -> None:
                page.evaluate(
                    _BRIDGE_SETUP,
                    [
                        (EXT_DIR / "background.js").read_text(encoding="utf-8"),
                        [_OWNER_TAB],
                        host_state,
                    ],
                )

            def load_content() -> None:
                page.add_script_tag(
                    content=(EXT_DIR / "content.js").read_text(encoding="utf-8")
                )
                page.wait_for_timeout(100)

            yield page, setup, load_content
        finally:
            browser.close()


def _emitted(page, kind: str) -> int:
    return sum(1 for t in page.evaluate("window.__emitted") if t == kind)


def test_a_revoked_recording_popup_stops_emitting_input(bridge) -> None:
    page, setup, load_content = bridge
    setup(None)
    reply = page.evaluate(
        "() => window.__panel({type: 'SET_RECORDING', active: true, windowId: 1})"
    )
    assert reply["ok"] is True and reply["tabId"] == 10
    page.evaluate("(tab) => window.__openTab(tab)", _POPUP_TAB)
    load_content()
    page.type("#field", "ab")
    assert _emitted(page, "EXTENSION_EVIDENCE") >= 2
    assert len(page.evaluate("window.__delivered")) >= 2

    page.evaluate("() => window.__closeTab(10)")
    page.wait_for_timeout(50)
    page.evaluate("() => { window.__emitted.length = 0; }")
    page.type("#field", "cd")
    page.click("#field")
    assert page.evaluate("window.__emitted") == []
    assert page.evaluate("window.__openadaptExtensionContent.attached.document") == 0


def test_a_revoked_run_popup_stops_its_observer(bridge) -> None:
    page, setup, load_content = bridge
    running = {"run_id": "run-1", "outcome": None, "halts": []}
    setup(running)
    synced = page.evaluate(
        "() => window.__panel({type: 'COPILOT_SYNC_STATE', windowId: 1})"
    )
    assert synced["ok"] is True
    page.evaluate("(tab) => window.__openTab(tab)", _POPUP_TAB)
    load_content()
    # While the run is live, the popup's observer reports a sign-in form.
    page.evaluate(
        "() => { document.getElementById('slot').innerHTML ="
        ' \'<input type="password" name="pw">\'; }'
    )
    page.wait_for_timeout(500)
    assert _emitted(page, "AUTH_INTERSTITIAL_DETECTED") >= 1
    page.evaluate("() => { document.getElementById('slot').innerHTML = ''; }")
    page.wait_for_timeout(400)

    page.evaluate(
        "() => { window.__hostState = {run_id: 'run-1',"
        " outcome: 'verified_done', halts: []}; }"
    )
    page.evaluate("() => window.__panel({type: 'COPILOT_SYNC_STATE', windowId: 1})")
    page.wait_for_timeout(50)
    page.evaluate("() => { window.__emitted.length = 0; }")
    page.evaluate(
        "() => { document.getElementById('slot').innerHTML ="
        ' \'<input type="password" name="pw2">\'; }'
    )
    page.wait_for_timeout(500)
    assert page.evaluate("window.__emitted") == []


def _highlight_state(run_id: str, outcome: str | None, caption: str) -> dict:
    return {
        "run_id": run_id,
        "outcome": outcome,
        "halts": [],
        "field_highlights": [
            {"dom_selector": "#patient-name", "badge_state": "halt", "caption": caption}
        ],
    }


def _ready(tab_id: int) -> dict:
    return {
        "op": "send",
        "msg": {"type": "CONTENT_READY"},
        "sender": {"tab": {"id": tab_id}, "frameId": 0},
    }


def test_a_run_that_cannot_bind_shows_its_captions_nowhere() -> None:
    # Run A ran on tab 30 and finished. Run B starts while the side panel's
    # window shows no web page, so B binds no tab: neither A's old tab nor
    # another window's tab may show B's captions.
    out = _run(
        {
            "lastFocusedWindowId": 2,
            "hostState": _highlight_state("run-a", None, "A"),
            "tabs": [
                {
                    "id": 30,
                    "windowId": 1,
                    "active": True,
                    "url": "https://emr.example.com/",
                },
                {
                    "id": 40,
                    "windowId": 2,
                    "active": True,
                    "url": "https://crm.example.org/",
                },
            ],
            "steps": [
                _sync(windowId=1),
                {
                    "op": "host",
                    "state": _highlight_state("run-a", "verified_done", "A"),
                },
                _sync(windowId=1),
                {"op": "host", "state": _highlight_state("run-b", None, "B")},
                _sync(),
                _ready(30),
                _ready(40),
                _sync(windowId=5),
            ],
        }
    )
    r = out["results"]
    assert r[0]["activeRunTabId"] == 30 and r[0]["highlightedTabs"] == [30]
    assert r[2]["highlightedTabs"] == [30]  # A's final captions stay on A's tab
    unbound = r[4]
    assert unbound["activeRunTabId"] is None
    assert unbound["highlightedTabs"] == []
    assert sorted(unbound["clearedTabs"]) == [30, 40]
    assert r[5]["highlightedTabs"] == [] and r[6]["highlightedTabs"] == []
    assert r[7]["activeRunTabId"] is None and r[7]["highlightedTabs"] == []


def test_final_captions_of_an_unseen_run_never_land_on_an_earlier_runs_tab() -> None:
    # The panel saw run A on tab 30, then first observes run B after B has
    # already finished. B was never bound here, so its final captions go
    # nowhere, not to A's tab.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _highlight_state("run-a", None, "A"),
            "tabs": [
                {
                    "id": 30,
                    "windowId": 1,
                    "active": True,
                    "url": "https://emr.example.com/",
                }
            ],
            "steps": [
                _sync(windowId=1),
                {
                    "op": "host",
                    "state": _highlight_state("run-b", "verified_done", "B"),
                },
                _sync(windowId=1),
                _ready(30),
            ],
        }
    )
    r = out["results"]
    assert r[0]["highlightedTabs"] == [30]
    assert r[2]["activeRunTabId"] is None
    assert r[2]["highlightedTabs"] == [] and r[2]["clearedTabs"] == [30]
    assert r[3]["highlightedTabs"] == []


# --- Terminal runs, closed run tabs, popup lookups, Start in another window --

TERMINAL_OUTCOMES = (
    "verified_done",
    "escalated_to_owner",
    "readback_refuted",
    "readback_incomplete",
    "delivery_uncertain",
    "aborted_by_human",
)

_EMR_TAB = {"id": 10, "windowId": 1, "active": True, "url": "https://emr.example.com/"}
_BILLING_TAB = {
    "id": 30,
    "windowId": 4,
    "active": True,
    "url": "https://billing.example.com/",
}


def _stop() -> dict:
    return {
        "op": "send",
        "msg": {"type": "SET_RECORDING", "active": False},
        "sender": SIDE_PANEL,
    }


@pytest.mark.parametrize("outcome", TERMINAL_OUTCOMES)
def test_a_terminal_run_overlapping_a_recording_revokes_its_tab_and_popups(
    outcome: str,
) -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB, _BILLING_TAB],
            "steps": [
                _start(window_id=1),
                _sync(tabId=30),
                {
                    "op": "open",
                    "tab": {
                        "id": 31,
                        "windowId": 4,
                        "openerTabId": 30,
                        "url": "https://billing.example.com/popup",
                    },
                },
                {"op": "host", "state": {**RUNNING, "outcome": outcome}},
                _sync(windowId=4),
                {"op": "evidence", "tabId": 30},
                {"op": "evidence", "tabId": 31},
                {"op": "evidence", "tabId": 10},
                # A later popup from the former run tab is not tracked either.
                {
                    "op": "open",
                    "tab": {
                        "id": 32,
                        "windowId": 4,
                        "openerTabId": 30,
                        "url": "https://billing.example.com/popup2",
                    },
                },
            ],
        }
    )
    r = out["results"]
    assert r[1]["activeRunTabId"] == 30 and r[2]["popups"] == [31]
    ended = r[4]
    assert ended["activeRunTabId"] is None and ended["popups"] == []
    assert ended["recording"] is True and ended["recordingTabId"] == 10
    assert r[5]["captured"] is False and r[6]["captured"] is False
    assert r[7]["captured"] is True
    assert r[8]["popups"] == []
    stops = {
        (m["tabId"], m["type"]) for m in out["tabMessages"] if m.get("active") is False
    }
    for tab_id in (30, 31):
        assert {(tab_id, "SET_RECORDING"), (tab_id, "SET_RUN_ACTIVE")} <= stops


@pytest.mark.parametrize(
    "outcome", (None, "halted_needs_human", "auth_required", "validation_blocked")
)
def test_a_paused_run_keeps_its_tab(outcome: str | None) -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": {**RUNNING, "outcome": outcome},
            "tabs": [_EMR_TAB, _BILLING_TAB],
            "steps": [_start(window_id=1), _sync(tabId=30), _sync(windowId=4)],
        }
    )
    assert out["results"][2]["activeRunTabId"] == 30


def test_a_closed_run_tab_never_rebinds_to_another_tab() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB],
            "steps": [
                _sync(windowId=1),
                {"op": "close", "tabId": 10},
                # Chrome activates an unrelated signed-in tab in the same window.
                {
                    "op": "open",
                    "tab": {
                        "id": 40,
                        "windowId": 1,
                        "url": "https://mail.example.org/",
                    },
                },
                _sync(windowId=1),
                _sync(windowId=1, tabId=40),
                _start(window_id=1),
                {"op": "evidence", "tabId": 40},
                _stop(),
                # A new run ID may bind the window's tab again.
                {"op": "host", "state": {**RUNNING, "run_id": "run-2"}},
                _sync(windowId=1),
            ],
        }
    )
    r = out["results"]
    assert r[0]["activeRunTabId"] == 10
    assert r[1]["activeRunTabId"] is None
    assert r[3]["activeRunTabId"] is None
    assert r[4]["activeRunTabId"] is None
    # Recording tab 40 is captured as the recording's own tab, not as a run tab.
    assert r[5]["recordingTabId"] == 40 and r[5]["activeRunTabId"] is None
    assert r[9]["activeRunTabId"] == 40
    run_active = [
        m["tabId"]
        for m in out["tabMessages"]
        if m["type"] == "SET_RUN_ACTIVE" and m["active"]
    ]
    # Tab 40 was told it is a run tab once: when run-2 bound it.
    assert run_active.count(40) == 1


_SLOW_POPUP = {
    "op": "open",
    "wait": False,
    "tab": {
        "id": 11,
        "windowId": 3,
        "openerTabId": 10,
        "url": "https://sso.example.com/login",
    },
}


def test_a_popup_lookup_that_settles_unchanged_still_tracks_the_popup() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabsGetDelayMs": 30,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                _SLOW_POPUP,
                {"op": "sleep", "ms": 60},
                {"op": "evidence", "tabId": 11},
            ],
        }
    )
    r = out["results"]
    assert r[2]["popups"] == [11] and r[3]["captured"] is True


@pytest.mark.parametrize("restart", (False, True))
def test_a_recording_stopped_during_the_popup_lookup_never_adds_the_popup(
    restart: bool,
) -> None:
    steps = [_start(window_id=1), _SLOW_POPUP, _stop()]
    if restart:
        # Same tab, so the opener is in scope again, but on a new recording.
        steps.append(_start(window_id=1))
    steps += [{"op": "sleep", "ms": 60}, {"op": "evidence", "tabId": 11}]
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabsGetDelayMs": 30,
            "tabs": [_EMR_TAB],
            "steps": steps,
        }
    )
    r = out["results"]
    assert r[-2]["popups"] == []
    assert r[-1]["captured"] is False
    assert r[-1]["recording"] is restart


def test_a_run_rebound_during_the_popup_lookup_never_adds_the_popup() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabsGetDelayMs": 40,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB],
            "steps": [
                _sync(tabId=10),
                _SLOW_POPUP,
                # run-1 ends and run-2 binds the same tab during the lookup.
                {"op": "host", "state": {**RUNNING, "outcome": "aborted_by_human"}},
                _sync(windowId=1),
                {"op": "host", "state": {**RUNNING, "run_id": "run-2"}},
                _sync(tabId=10),
                {"op": "sleep", "ms": 80},
            ],
        }
    )
    r = out["results"]
    assert r[3]["activeRunTabId"] is None
    assert r[5]["activeRunTabId"] == 10
    assert r[-1]["popups"] == []


def test_start_in_a_window_without_a_web_tab_fails_while_another_records() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 2,
            "tabs": [
                _EMR_TAB,
                {"id": 20, "windowId": 2, "active": True, "url": "chrome://newtab/"},
            ],
            "steps": [
                _start(window_id=1),
                _start(window_id=2),
                {"op": "evidence", "tabId": 10},
            ],
        }
    )
    first, second, probe = out["results"]
    assert first["reply"]["ok"] is True and first["reply"]["tabId"] == 10
    reply = second["reply"]
    assert reply["ok"] is False
    assert reply["error"] == "recording_needs_web_page"
    assert reply["tabId"] is None
    # Window 1's recording is untouched and still reported as running.
    assert reply["active"] is True
    assert second["recording"] is True and second["recordingTabId"] == 10
    assert probe["captured"] is True


# --- Captions and capture follow the run ID (Codex P1s on #2805) ------------

_RUN_A_TAB = {
    "id": 30,
    "windowId": 1,
    "active": True,
    "url": "https://emr.example.com/",
}
_OTHER_WINDOW_TAB = {
    "id": 40,
    "windowId": 2,
    "active": True,
    "url": "https://crm.example.org/",
}
_RECORDED_TAB = {
    "id": 50,
    "windowId": 3,
    "active": True,
    "url": "https://ehr.example.net/",
}


@pytest.mark.parametrize("panel_window", (2, 5))
def test_a_new_run_never_inherits_the_previous_runs_tab(panel_window: int) -> None:
    # Run A runs on tab 30. The panel misses A's end and first sees run B from
    # window 2 (a web tab) or window 5 (no web tab). B must not use tab 30 for
    # captions or capture; A's captions there are cleared.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _highlight_state("run-a", None, "A"),
            "tabs": [_RUN_A_TAB, _OTHER_WINDOW_TAB, _RECORDED_TAB],
            "steps": [
                _start(window_id=3),
                _sync(windowId=1),
                {"op": "host", "state": _highlight_state("run-b", None, "B")},
                _sync(windowId=panel_window),
                _ready(30),
                {"op": "evidence", "tabId": 30},
                {"op": "evidence", "tabId": 40},
                {"op": "evidence", "tabId": 50},
            ],
        }
    )
    r = out["results"]
    assert r[1]["activeRunTabId"] == 30 and r[1]["highlightedTabs"] == [30]
    b = r[3]
    assert 30 in b["clearedTabs"] and 30 not in b["highlightedTabs"]
    assert r[4]["highlightedTabs"] == []  # a reload of tab 30 gets nothing back
    assert r[5]["captured"] is False
    assert r[7]["captured"] is True  # the recording's own tab
    if panel_window == 2:
        assert b["activeRunTabId"] == 40 and b["highlightedTabs"] == [40]
        assert r[6]["captured"] is True
    else:
        assert b["activeRunTabId"] is None and b["highlightedTabs"] == []
        assert r[6]["captured"] is False
    run_off = [
        m["tabId"]
        for m in out["tabMessages"]
        if m["type"] == "SET_RUN_ACTIVE" and m["active"] is False
    ]
    assert 30 in run_off


def test_a_closed_run_tab_moves_neither_captions_nor_capture() -> None:
    # Run A's tab closes and Chrome activates an unrelated tab in the same
    # window. Neither A's live nor its final captions, nor capture, may move
    # there. A later run B binds that tab normally.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _highlight_state("run-a", None, "A"),
            "tabs": [_RUN_A_TAB, _RECORDED_TAB],
            "steps": [
                _start(window_id=3),
                _sync(windowId=1),
                {"op": "close", "tabId": 30},
                {
                    "op": "open",
                    "tab": {
                        "id": 41,
                        "windowId": 1,
                        "url": "https://mail.example.org/",
                    },
                },
                _sync(windowId=1),
                _ready(41),
                {"op": "evidence", "tabId": 41},
                {
                    "op": "host",
                    "state": _highlight_state("run-a", "verified_done", "A"),
                },
                _sync(windowId=1),
                _ready(41),
                {"op": "host", "state": _highlight_state("run-b", None, "B")},
                _sync(windowId=1),
            ],
        }
    )
    r = out["results"]
    assert r[1]["activeRunTabId"] == 30 and r[1]["highlightedTabs"] == [30]
    live = r[4]
    assert live["activeRunTabId"] is None
    assert live["highlightedTabs"] == [] and 41 in live["clearedTabs"]
    assert r[5]["highlightedTabs"] == []
    assert r[6]["captured"] is False
    final = r[8]
    assert final["activeRunTabId"] is None and final["highlightedTabs"] == []
    assert r[9]["highlightedTabs"] == []
    assert r[11]["activeRunTabId"] == 41 and r[11]["highlightedTabs"] == [41]


@pytest.mark.parametrize("outcome", TERMINAL_OUTCOMES)
def test_a_terminal_run_revokes_capture_and_captions_beyond_its_own_tab(
    outcome: str,
) -> None:
    # Run on tab 30 with popup 31, recording on tab 50. On every terminal
    # outcome the run tab and popup leave capture, the popup and every other
    # tab lose the captions, and only tab 30 keeps that run's final captions.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _highlight_state("run-a", None, "A"),
            "tabs": [_RUN_A_TAB, _RECORDED_TAB],
            "steps": [
                _start(window_id=3),
                _sync(windowId=1),
                {
                    "op": "open",
                    "tab": {
                        "id": 31,
                        "windowId": 1,
                        "openerTabId": 30,
                        "url": "https://sso.example.com/login",
                    },
                },
                _ready(31),
                {"op": "host", "state": _highlight_state("run-a", outcome, "A")},
                _sync(windowId=1),
                _ready(31),
                _ready(50),
                _ready(30),
                {"op": "evidence", "tabId": 30},
                {"op": "evidence", "tabId": 31},
                {"op": "evidence", "tabId": 50},
                {"op": "host", "state": _highlight_state("run-b", None, "B")},
                _sync(windowId=3),
            ],
        }
    )
    r = out["results"]
    assert r[2]["popups"] == [31] and r[3]["highlightedTabs"] == [31]
    ended = r[5]
    assert ended["activeRunTabId"] is None and ended["popups"] == []
    assert ended["highlightedTabs"] == [30]
    assert {31, 50} <= set(ended["clearedTabs"])
    assert r[6]["highlightedTabs"] == [] and r[7]["highlightedTabs"] == []
    assert r[8]["highlightedTabs"] == [30]
    assert r[9]["captured"] is False and r[10]["captured"] is False
    assert r[11]["captured"] is True
    # The next run takes another tab: run A's final captions leave tab 30.
    nxt = r[13]
    assert nxt["activeRunTabId"] == 50 and nxt["highlightedTabs"] == [50]
    assert 30 in nxt["clearedTabs"]


def test_overlapping_starts_in_a_window_without_a_web_tab_both_fail() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 2,
            "tabs": [
                _EMR_TAB,
                {"id": 20, "windowId": 2, "active": True, "url": "chrome://newtab/"},
            ],
            "steps": [
                _start(window_id=1),
                {
                    "op": "sendAll",
                    "msgs": [
                        {"type": "SET_RECORDING", "active": True, "windowId": 2},
                        {"type": "SET_RECORDING", "active": True, "windowId": 2},
                    ],
                    "sender": SIDE_PANEL,
                },
                {"op": "evidence", "tabId": 10},
            ],
        }
    )
    first, pair, probe = out["results"]
    assert first["reply"]["ok"] is True and first["reply"]["tabId"] == 10
    superseded, latest = pair["replies"]
    # The superseded Start never reports window 1's tab as its own.
    assert superseded == {
        "ok": False,
        "error": "superseded",
        "active": True,
        "tabId": None,
    }
    assert latest["ok"] is False and latest["tabId"] is None
    assert latest["error"] == "recording_needs_web_page"
    assert pair["recording"] is True and pair["recordingTabId"] == 10
    assert probe["captured"] is True


# Tab 40 is an unrelated signed-in site Chrome activates in the run's window.
_MAIL_TAB = {"id": 40, "windowId": 1, "url": "https://mail.example.org/"}


def test_a_run_tab_closed_while_host_sync_fails_is_revoked() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB],
            "steps": [
                _sync(windowId=1),
                {"op": "hostFails", "fails": True},
                _sync(windowId=1),
                {"op": "close", "tabId": 10},
                {"op": "open", "tab": _MAIL_TAB},
                {"op": "hostFails", "fails": False},
                _sync(windowId=1),
                _sync(windowId=1, tabId=40),
                {"op": "evidence", "tabId": 40},
            ],
        }
    )
    r = out["results"]
    assert r[0]["activeRunTabId"] == 10
    # The failed sync drops capture at once.
    assert r[2]["reply"]["ok"] is False and r[2]["activeRunTabId"] is None
    # On recovery the same run binds neither the newly active tab nor an
    # explicit one.
    assert r[6]["reply"]["ok"] is True and r[6]["activeRunTabId"] is None
    assert r[7]["activeRunTabId"] is None
    assert r[8]["captured"] is False
    assert not any(
        m["tabId"] == 40 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )


def test_a_run_recovering_from_failed_sync_returns_to_its_own_tab() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB],
            "steps": [
                _sync(windowId=1),
                {"op": "hostFails", "fails": True},
                _sync(windowId=1),
                # Tab 10 stays open, but tab 40 is now the active one.
                {"op": "open", "tab": _MAIL_TAB},
                {"op": "activate", "tabId": 40},
                {"op": "hostFails", "fails": False},
                _sync(windowId=1),
            ],
        }
    )
    r = out["results"]
    assert r[2]["activeRunTabId"] is None
    assert r[6]["activeRunTabId"] == 10


def _session_after(steps: list[dict]) -> dict:
    """What chrome.storage.session holds when a first worker stops."""
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB],
            "steps": steps,
        }
    )
    return out["sessionStore"]


def _restarted(store: dict, steps: list[dict], tabs: list[dict]) -> list[dict]:
    """Run steps on a new worker whose session storage resolves late."""
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": tabs,
            "steps": steps,
        }
    )
    return out["results"]


_MAIL_ACTIVE = {**_MAIL_TAB, "active": True}
_EMR_BEHIND = {**_EMR_TAB, "active": False}


def test_a_run_tab_closed_after_a_worker_restart_is_revoked() -> None:
    store = _session_after([_sync(windowId=1)])
    # The run tab closes first thing on the new worker, before storage loads.
    r = _restarted(
        store,
        [
            {"op": "close", "tabId": 10},
            _sync(windowId=1),
            _sync(windowId=1, tabId=40),
            {"op": "evidence", "tabId": 40},
        ],
        [_EMR_BEHIND, _MAIL_ACTIVE],
    )
    assert r[1]["activeRunTabId"] is None
    assert r[2]["activeRunTabId"] is None
    assert r[3]["captured"] is False


def test_a_restarted_worker_rebinds_the_run_to_its_own_tab_only() -> None:
    store = _session_after([_sync(windowId=1)])
    r = _restarted(
        store,
        [_sync(windowId=1), {"op": "close", "tabId": 10}, _sync(windowId=1)],
        [_EMR_BEHIND, _MAIL_ACTIVE],
    )
    # The poll waits for storage, then returns to tab 10, not active tab 40.
    assert r[0]["activeRunTabId"] == 10
    assert r[1]["activeRunTabId"] is None
    assert r[2]["activeRunTabId"] is None


def test_a_poll_before_storage_loads_never_binds_a_revoked_run() -> None:
    store = _session_after([_sync(windowId=1), {"op": "close", "tabId": 10}])
    # The tab closed on the old worker; the new worker's first poll arrives
    # before storage resolves, with an unrelated tab active.
    r = _restarted(
        store,
        [_sync(windowId=1), {"op": "evidence", "tabId": 40}],
        [_MAIL_ACTIVE],
    )
    assert r[0]["activeRunTabId"] is None
    assert r[1]["captured"] is False


# --- Captions never outlive a failed poll or a worker restart ---------------

_CAPTIONED = _highlight_state("run-1", None, "A")


def _highlighted_anywhere(results: list[dict]) -> set[int]:
    return {tab for r in results for tab in r.get("highlightedTabs", [])}


def test_captions_never_move_to_another_tab_across_a_failed_poll() -> None:
    # The run tab closes while sync fails and Chrome activates tab 40. Neither
    # the recovered run's captions nor its final ones may reach tab 40.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _CAPTIONED,
            "tabs": [_EMR_TAB],
            "steps": [
                _sync(windowId=1),
                {"op": "hostFails", "fails": True},
                _sync(windowId=1),
                {"op": "close", "tabId": 10},
                {"op": "open", "tab": _MAIL_TAB},
                _ready(40),
                {"op": "hostFails", "fails": False},
                _sync(windowId=1),
                _ready(40),
                {
                    "op": "host",
                    "state": _highlight_state("run-1", "verified_done", "A"),
                },
                _sync(windowId=1),
                _ready(40),
            ],
        }
    )
    r = out["results"]
    assert r[0]["highlightedTabs"] == [10]
    assert 40 not in _highlighted_anywhere(r)
    assert r[7]["activeRunTabId"] is None and 40 in r[7]["clearedTabs"]


def test_captions_return_only_to_the_run_tab_after_a_failed_poll() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _CAPTIONED,
            "tabs": [_EMR_TAB],
            "steps": [
                _sync(windowId=1),
                {"op": "hostFails", "fails": True},
                _sync(windowId=1),
                {"op": "open", "tab": _MAIL_TAB},
                {"op": "activate", "tabId": 40},
                _ready(40),
                {"op": "hostFails", "fails": False},
                _sync(windowId=1),
                _ready(40),
            ],
        }
    )
    r = out["results"]
    assert 40 not in _highlighted_anywhere(r)
    assert r[7]["activeRunTabId"] == 10 and r[7]["highlightedTabs"] == [10]
    assert 40 in r[7]["clearedTabs"]


def _restarted_with_captions(store: dict, steps: list[dict]) -> list[dict]:
    return _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _CAPTIONED,
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [_EMR_BEHIND, _MAIL_ACTIVE],
            "steps": steps,
        }
    )["results"]


def test_a_restarted_worker_returns_captions_only_to_the_bound_tab() -> None:
    store = _session_after([_sync(windowId=1)])
    r = _restarted_with_captions(
        store, [_ready(40), _sync(windowId=1), _ready(40), _ready(10)]
    )
    assert r[1]["activeRunTabId"] == 10 and r[1]["highlightedTabs"] == [10]
    assert 40 in r[1]["clearedTabs"]
    assert 40 not in _highlighted_anywhere(r)
    assert r[3]["highlightedTabs"] == [10]


def test_a_restarted_worker_shows_a_revoked_runs_captions_nowhere() -> None:
    store = _session_after([_sync(windowId=1)])
    r = _restarted_with_captions(
        store,
        [
            {"op": "close", "tabId": 10},
            _sync(windowId=1),
            _ready(40),
            _sync(windowId=1, tabId=40),
            _ready(40),
        ],
    )
    assert r[1]["activeRunTabId"] is None
    assert _highlighted_anywhere(r) == set()
