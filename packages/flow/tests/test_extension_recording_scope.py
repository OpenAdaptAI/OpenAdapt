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
        const reply = { request_id: msg.request_id, type: 'COPILOT_STATE', ok: true, state: hostState };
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
  storage: { session: { get: () => Promise.resolve({}), set: () => Promise.resolve() } },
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
    get: (id) => Promise.resolve(tabs.find((t) => t.id === id) || null),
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
    else if (step.op === 'evidence') Object.assign(r, await evidence(step.tabId, step.frameId));
    else if (step.op === 'open') {
      const tab = Object.assign({ active: true }, step.tab);
      tabs.push(tab);
      listeners.tabsCreated.forEach((fn) => fn(tab));
      await tick();
    } else if (step.op === 'close') {
      tabs = tabs.filter((t) => t.id !== step.tabId);
      listeners.tabsRemoved.forEach((fn) => fn(step.tabId, {}));
      await tick();
    } else if (step.op === 'host') hostState = step.state;
    else if (step.op === 'tick') await tick();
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
  console.log(JSON.stringify({ results, queries, tabMessages }));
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
    assert start["recording"] is False and start["recordingTabId"] is None
    assert probe["captured"] is False
    assert all(q.get("lastFocusedWindow") is True for q in out["queries"])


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
