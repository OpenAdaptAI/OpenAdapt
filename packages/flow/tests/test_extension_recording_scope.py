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

const listeners = { onMessage: [], tabsCreated: [], tabsUpdated: [], tabsRemoved: [] };
const webRequest = { onBeforeRequest: [], onCompleted: [] };
let tabs = scenario.tabs.slice();
let lastFocusedWindowId = scenario.lastFocusedWindowId;
let hostState = scenario.hostState || null;
let hostFails = false;
// The host replies this many ms late, so steps can run while a poll waits.
let hostDelayMs = 0;
// chrome.storage.session survives a worker restart: a scenario may start from
// the store a previous worker left behind, read back after a delay.
const sessionStore = Object.assign({}, scenario.sessionStore || {});
// The first `storageGetFailures` reads reject (`storageGetFailureDelayMs`
// late); every write is logged per step.
let storageGetFailures = scenario.storageGetFailures || 0;
// A write whose value for `key` names `tabId` rejects and stores nothing; a
// rule with no `tabId` rejects every write that includes `key`.
// A rejected write fails as late as a landing write would.
let storageSetRejects = scenario.storageSetRejects || [];
// Writes resolve (and land) this many ms late, so steps can run mid-write.
let storageSetDelayMs = scenario.storageSetDelayMs || 0;
// Writes started, rejected or not. 'waitStorageSet' resolves once `count`
// (default 1) have started since the last 'begin', even if they already have.
let setsStarted = 0;
let setsAtBegin = 0;
let onSetStarted = () => {};
// With `storageRemove`, removals settle this many ms late, and reject (storing
// nothing) while `storageRemoveFails` is set.
let storageRemoveDelayMs = 0;
let storageRemoveFails = false;
// Tabs acknowledge messages this many ms late, so steps can run mid-broadcast.
let tabSendDelayMs = 0;
const inFlight = {};
const sessionSets = [];
let stepIndex = -1;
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
        setTimeout(() => msgListeners.forEach((fn) => fn(reply)), hostDelayMs);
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
        if (storageGetFailures > 0) {
          storageGetFailures -= 1;
          const err = new Error('session read failed');
          if (!scenario.storageGetFailureDelayMs) return Promise.reject(err);
          return new Promise((_, j) => setTimeout(() => j(err), scenario.storageGetFailureDelayMs));
        }
        const out = {};
        for (const k of keys) if (k in sessionStore) out[k] = JSON.parse(JSON.stringify(sessionStore[k]));
        if (!scenario.storageGetDelayMs) return Promise.resolve(out);
        return new Promise((r) => setTimeout(() => r(out), scenario.storageGetDelayMs));
      },
      set: (obj) => {
        setsStarted += 1;
        onSetStarted();
        const rejected = storageSetRejects.some((r) =>
          'tabId' in r ? obj[r.key] && obj[r.key].tabId === r.tabId : r.key in obj
        );
        if (rejected) {
          const err = new Error('session write failed');
          if (!storageSetDelayMs) return Promise.reject(err);
          return new Promise((_, j) => setTimeout(() => j(err), storageSetDelayMs));
        }
        const step = stepIndex;
        const copy = JSON.parse(JSON.stringify(obj));
        const land = () => {
          sessionSets.push({ step, keys: Object.keys(copy).sort(), values: copy });
          Object.assign(sessionStore, JSON.parse(JSON.stringify(copy)));
        };
        if (!storageSetDelayMs) {
          land();
          return Promise.resolve();
        }
        return new Promise((r) => setTimeout(() => { land(); r(); }, storageSetDelayMs));
      },
      // Only with `storageRemove`: removing keys succeeds even while writes
      // reject (unless `storageRemoveFails`).
      remove: scenario.storageRemove
        ? (keys) => {
            const fails = storageRemoveFails;
            const settle = () => {
              if (fails) throw new Error('session remove failed');
              for (const k of [].concat(keys)) delete sessionStore[k];
            };
            if (!storageRemoveDelayMs) return new Promise((r) => r(settle()));
            return new Promise((r) => setTimeout(r, storageRemoveDelayMs)).then(settle);
          }
        : undefined,
    },
  },
  tabs: {
    onCreated: { addListener: (fn) => listeners.tabsCreated.push(fn) },
    onUpdated: { addListener: (fn) => listeners.tabsUpdated.push(fn) },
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
      const m = { step: stepIndex, tabId, type: msg.type, active: msg.active };
      if (Array.isArray(msg.highlights)) m.highlights = msg.highlights.length;
      tabMessages.push(m);
      if (cb && tabSendDelayMs) setTimeout(cb, tabSendDelayMs);
      else if (cb) cb();
    },
  },
  windows: {
    onRemoved: { addListener: () => {} },
    onFocusChanged: { addListener: () => {} },
    update: () => Promise.resolve(),
  },
  webRequest: {
    onBeforeRequest: { addListener: (fn) => webRequest.onBeforeRequest.push(fn) },
    onBeforeSendHeaders: { addListener: () => {} },
    onCompleted: { addListener: (fn) => webRequest.onCompleted.push(fn) },
    onErrorOccurred: { addListener: () => {} },
  },
};
const ctx = vm.createContext({
  chrome: chromeMock, globalThis: {}, importScripts: () => {},
  URL, URLSearchParams, TextDecoder, atob, Date, Map, Set, Promise, setTimeout, clearTimeout,
});
ctx.globalThis = ctx;
const redactPath = require('path').join(require('path').dirname(bgPath), 'network_redact.js');
vm.runInContext(fs.readFileSync(redactPath, 'utf8'), ctx);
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
    stepIndex += 1;
    const r = { op: step.op };
    const messagesBefore = tabMessages.length;
    if (step.op === 'send') r.reply = await send(step.msg, step.sender);
    else if (step.op === 'sendAll') {
      // Messages sent back to back, before any reply arrives.
      r.replies = await Promise.all(step.msgs.map((m) => send(m, step.sender)));
    }
    else if (step.op === 'begin') {
      // Sent now; its reply is collected by a later 'await' step.
      setsAtBegin = setsStarted;
      inFlight[step.id] = send(step.msg, step.sender);
    }
    else if (step.op === 'waitStorageSet') {
      const want = step.count || 1;
      await new Promise((resolve, reject) => {
        const fail = () => reject(new Error(`waitStorageSet: ${setsStarted - setsAtBegin} of ${want} writes started`));
        const timer = setTimeout(fail, 2000);
        onSetStarted = () => setsStarted - setsAtBegin >= want && (clearTimeout(timer), resolve());
        onSetStarted();
      });
      onSetStarted = () => {};
    }
    else if (step.op === 'await') r.reply = await inFlight[step.id];
    else if (step.op === 'storageSetDelay') storageSetDelayMs = step.ms;
    else if (step.op === 'tabSendDelay') tabSendDelayMs = step.ms;
    else if (step.op === 'evidence') Object.assign(r, await evidence(step.tabId, step.frameId));
    else if (step.op === 'open') {
      const tab = Object.assign({ active: true }, step.tab);
      // `stored` is what chrome.tabs.get reports once the tab exists.
      tabs.push(Object.assign({}, tab, step.stored || {}));
      listeners.tabsCreated.forEach((fn) => fn(tab));
      // A tab opened on a web page loads it: its page reports in with the
      // window.opener a popup keeps, unless the step says otherwise.
      const isWeb = (u) => typeof u === 'string' && /^https?:/.test(u);
      let ready = null;
      if (step.ready !== false && (isWeb(tab.url) || isWeb(tab.pendingUrl))) {
        ready = send(
          Object.assign({ type: 'CONTENT_READY', hasOpener: true }, step.ready || {}),
          { tab: { id: tab.id, url: tab.url || tab.pendingUrl }, frameId: 0 }
        );
      }
      if (step.wait !== false) {
        await ready;
        await tick();
      }
    } else if (step.op === 'saveStart' || step.op === 'saveDone') {
      // A POST from the tab: its request starts, and later completes.
      const details = {
        requestId: step.requestId, method: 'POST', url: step.url, type: 'xmlhttprequest',
        tabId: step.tabId, frameId: 0, timeStamp: Date.now(), statusCode: 201,
        requestHeaders: [], responseHeaders: [],
      };
      const fns = step.op === 'saveStart' ? webRequest.onBeforeRequest : webRequest.onCompleted;
      fns.forEach((fn) => fn(details));
    } else if (step.op === 'update') {
      const i = tabs.findIndex((t) => t.id === step.tabId);
      const change = step.change;
      if (i >= 0 && change.url) tabs[i] = Object.assign({}, tabs[i], { url: change.url });
      // A page Chrome does not name (a browser page or about:blank).
      if (i >= 0 && step.hidden) {
        tabs[i] = Object.assign({}, tabs[i]);
        delete tabs[i].url;
        delete tabs[i].pendingUrl;
      }
      const tab = i >= 0 ? tabs[i] : { id: step.tabId };
      listeners.tabsUpdated.forEach((fn) => fn(step.tabId, change, tab));
      await tick();
    } else if (step.op === 'close') {
      tabs = tabs.filter((t) => t.id !== step.tabId);
      listeners.tabsRemoved.forEach((fn) => fn(step.tabId, {}));
      await tick();
    } else if (step.op === 'host') hostState = step.state;
    else if (step.op === 'hostFails') hostFails = step.fails;
    else if (step.op === 'hostDelay') hostDelayMs = step.ms;
    else if (step.op === 'storageSetRejects') storageSetRejects = step.rejects;
    else if (step.op === 'storageRemove') {
      storageRemoveDelayMs = step.ms || 0;
      storageRemoveFails = Boolean(step.fails);
    }
    else if (step.op === 'activate') {
      const target = tabs.find((t) => t.id === step.tabId);
      tabs = tabs.map((t) => (t.windowId === target.windowId ? Object.assign({}, t, { active: t.id === step.tabId }) : t));
    }
    else if (step.op === 'tick') await tick();
    else if (step.op === 'sleep') await new Promise((r) => setTimeout(r, step.ms));
    r.recording = api.recording;
    r.recordingTabId = api.recordingTabId;
    r.activeRunTabId = api.activeRunTabId;
    r.lastRunTabId = api.lastRunTabId;
    r.lastRunConfirmedTerminal = api.lastRunConfirmedTerminal;
    r.popups = api.trackedPopups.map((p) => p.childTabId);
    const highlightMessages = tabMessages
      .slice(messagesBefore)
      .filter((m) => m.type === 'COPILOT_APPLY_HIGHLIGHTS');
    r.highlightedTabs = highlightMessages.filter((m) => m.highlights > 0).map((m) => m.tabId);
    r.clearedTabs = highlightMessages.filter((m) => m.highlights === 0).map((m) => m.tabId);
    r.saves = delivered.filter((e) => e.kind === 'network_save').map((e) => e.url);
    results.push(r);
  }
  await tick();
  console.log(JSON.stringify({ results, queries, tabMessages, sessionStore, sessionSets }));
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
      // Tab 11 is a popup tab 10 opened: its page keeps window.opener.
      if (msg.type === 'CONTENT_READY') msg = Object.assign({}, msg, { hasOpener: true });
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


def _caption_ready(tab_id: int) -> dict:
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
                _caption_ready(30),
                _caption_ready(40),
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
                _caption_ready(30),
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
                _caption_ready(30),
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
                _caption_ready(41),
                {"op": "evidence", "tabId": 41},
                {
                    "op": "host",
                    "state": _highlight_state("run-a", "verified_done", "A"),
                },
                _sync(windowId=1),
                _caption_ready(41),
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
                _caption_ready(31),
                {"op": "host", "state": _highlight_state("run-a", outcome, "A")},
                _sync(windowId=1),
                _caption_ready(31),
                _caption_ready(50),
                _caption_ready(30),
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
                _caption_ready(40),
                {"op": "hostFails", "fails": False},
                _sync(windowId=1),
                _caption_ready(40),
                {
                    "op": "host",
                    "state": _highlight_state("run-1", "verified_done", "A"),
                },
                _sync(windowId=1),
                _caption_ready(40),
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
                _caption_ready(40),
                {"op": "hostFails", "fails": False},
                _sync(windowId=1),
                _caption_ready(40),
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
        store,
        [_caption_ready(40), _sync(windowId=1), _caption_ready(40), _caption_ready(10)],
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
            _caption_ready(40),
            _sync(windowId=1, tabId=40),
            _caption_ready(40),
        ],
    )
    assert r[1]["activeRunTabId"] is None
    assert _highlighted_anywhere(r) == set()


def test_a_failed_session_read_keeps_the_run_unbound_until_a_read_succeeds() -> None:
    bound = _session_after([_sync(windowId=1)])
    revoked = _session_after([_sync(windowId=1), {"op": "close", "tabId": 10}])
    steps = [_sync(windowId=1), {"op": "evidence", "tabId": 40}, _sync(windowId=1)]
    tabs = [_EMR_BEHIND, _MAIL_ACTIVE]
    # The worker-start read, which the first poll waits on, fails; the second
    # poll reads storage again.
    on_bound = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "sessionStore": bound,
            "storageGetFailures": 1,
            "tabs": tabs,
            "steps": steps,
        }
    )["results"]
    assert on_bound[0]["activeRunTabId"] is None
    assert on_bound[1]["captured"] is False
    # Once the read succeeds the run returns to its own tab, not active tab 40.
    assert on_bound[2]["activeRunTabId"] == 10
    on_revoked = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "sessionStore": revoked,
            "storageGetFailures": 1,
            "tabs": [_MAIL_ACTIVE],
            "steps": steps,
        }
    )["results"]
    assert on_revoked[0]["activeRunTabId"] is None
    assert on_revoked[1]["captured"] is False
    assert on_revoked[2]["activeRunTabId"] is None


def test_a_tab_closed_in_a_failed_read_revokes_its_own_run() -> None:
    # An older run was revoked earlier; run-1 is bound to tab 20.
    store = {
        "openadapt_copilot_revoked_run": "run-0",
        "openadapt_copilot_bound_run": {"runId": "run-1", "tabId": 20},
    }
    run_tab = {
        "id": 20,
        "windowId": 1,
        "active": False,
        "url": "https://emr.example.com/",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "sessionStore": store,
            # The worker-start read fails, and fails again as tab 20 closes;
            # the next poll's read succeeds.
            "storageGetFailures": 2,
            "tabs": [run_tab, _MAIL_ACTIVE],
            "steps": [
                _sync(windowId=1),
                {"op": "close", "tabId": 20},
                _sync(windowId=1),
                {"op": "evidence", "tabId": 40},
                _sync(windowId=1, tabId=40),
            ],
        }
    )
    r = out["results"]
    assert r[0]["activeRunTabId"] is None
    assert r[2]["activeRunTabId"] is None
    assert r[3]["captured"] is False
    assert r[4]["activeRunTabId"] is None
    assert out["sessionStore"]["openadapt_copilot_revoked_run"] == "run-1"
    assert out["sessionStore"]["openadapt_copilot_bound_run"] == {
        "runId": "run-1",
        "tabId": None,
    }


def test_closing_the_run_tab_writes_revocation_and_cleared_tab_in_one_set() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB],
            "steps": [_sync(windowId=1), {"op": "close", "tabId": 10}],
        }
    )
    revoked_key = "openadapt_copilot_revoked_run"
    bound_key = "openadapt_copilot_bound_run"
    on_close = [
        s
        for s in out["sessionSets"]
        if s["step"] == 1 and (revoked_key in s["keys"] or bound_key in s["keys"])
    ]
    # Every write is the whole run state: none stores the cleared tab without
    # the revocation, or the revocation with the tab still bound.
    assert on_close
    for write in on_close:
        values = write["values"]
        assert values[revoked_key] == "run-1"
        assert values[bound_key] == {"runId": "run-1", "tabId": None}
        assert values["openadapt_copilot_last_run"] is None


_BOUND_KEY = "openadapt_copilot_bound_run"


@pytest.mark.parametrize("explicit", (False, True))
def test_a_run_binds_no_tab_until_its_binding_is_stored(explicit: bool) -> None:
    sync = _sync(windowId=1, tabId=10) if explicit else _sync(windowId=1)
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB],
            "storageSetRejects": [{"key": _BOUND_KEY, "tabId": 10}],
            "steps": [
                sync,
                {"op": "storageSetRejects", "rejects": []},
                sync,
            ],
        }
    )
    failed, _, stored = out["results"]
    # The write naming tab 10 failed: a restarted worker would read the run
    # as unbound, so this worker must not capture tab 10 either.
    assert failed["activeRunTabId"] is None
    assert not any(
        m["step"] == 0 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    first_writes = [
        s["values"][_BOUND_KEY]
        for s in out["sessionSets"]
        if s["step"] == 0 and _BOUND_KEY in s["keys"]
    ]
    assert first_writes == [{"runId": "run-1", "tabId": None}]
    # Once a write succeeds, the run binds the tab that write stored.
    assert stored["activeRunTabId"] == 10
    assert out["sessionStore"][_BOUND_KEY] == {"runId": "run-1", "tabId": 10}


_POPUPS_KEY = "openadapt_copilot_popups"
_COMMITTED_KEY = "openadapt_copilot_committed_run"
_POPUP_TAB = {
    "id": 11,
    "windowId": 2,
    "openerTabId": 10,
    "url": "https://idp.example.com/",
}


def test_a_new_run_never_inherits_a_popup_restored_after_a_worker_restart() -> None:
    first = _session_after([_sync(windowId=1), {"op": "open", "tab": _POPUP_TAB}])
    assert [p["childTabId"] for p in first[_POPUPS_KEY]] == [11]
    # The new worker restores popup 11 with no run tab active; run 2 then
    # binds tab 10, the tab that opened it for run 1.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": {"run_id": "run-2", "outcome": None, "halts": []},
            "sessionStore": first,
            "storageGetDelayMs": 40,
            "tabs": [_EMR_TAB, _POPUP_TAB],
            "steps": [
                _sync(windowId=1),
                {
                    "op": "send",
                    "msg": {"type": "CONTENT_READY"},
                    "sender": {"tab": {"id": 11}},
                },
            ],
        }
    )
    sync, ready = out["results"]
    assert sync["activeRunTabId"] == 10
    assert sync["popups"] == []
    assert ready["reply"]["runActive"] is False
    assert out["sessionStore"][_POPUPS_KEY] == []
    assert out["sessionStore"][_BOUND_KEY] == {"runId": "run-2", "tabId": 10}
    assert any(
        m["tabId"] == 11 and m["type"] == "SET_RUN_ACTIVE" and m["active"] is False
        for m in out["tabMessages"]
    )
    # The cleared popups are stored with run 2, before it binds its tab, and
    # run 2 is never stored with run 1's popup.
    run_2_sets = [
        s["values"]
        for s in out["sessionSets"]
        if (s["values"].get(_BOUND_KEY) or {}).get("runId") == "run-2"
    ]
    # Run 1 stays the binding in force in storage until run 2 is taken.
    assert run_2_sets[0] == {
        _BOUND_KEY: {"runId": "run-2", "tabId": None},
        _LAST_RUN_KEY: None,
        _POPUPS_KEY: [],
        _COMMITTED_KEY: {"runId": "run-1", "tabId": 10},
    }
    assert out["sessionStore"][_COMMITTED_KEY] is None
    assert all(v[_POPUPS_KEY] == [] for v in run_2_sets)


_PAUSED_STORE = {
    "openadapt_copilot_auth_pause": [
        {
            "paused": True,
            "kind": "mfa",
            "tabId": 10,
            "origin": "https://emr.example.com",
            "signals": ["otp_field"],
            "detectedAt": 1,
            "hostAcked": False,
            "mode": "capture_paused_local",
        }
    ]
}


def test_recording_waits_for_a_stored_sign_in_pause_to_load() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "sessionStore": _PAUSED_STORE,
            "storageGetDelayMs": 40,
            "tabs": [_EMR_TAB],
            "steps": [_start(window_id=1), {"op": "evidence", "tabId": 10}],
        }
    )
    start, probe = out["results"]
    assert start["reply"]["ok"] is True and start["recordingTabId"] == 10
    # Start waited for storage, so tab 10 is known to be paused.
    assert probe["captured"] is False


def test_recording_never_starts_while_session_state_is_unknown() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "sessionStore": _PAUSED_STORE,
            # The worker-start read, which the first Start waits on, fails.
            "storageGetFailures": 1,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {"op": "evidence", "tabId": 10},
                _start(window_id=1),
                {"op": "evidence", "tabId": 10},
            ],
        }
    )
    refused, before, started, after = out["results"]
    assert refused["reply"] == {
        "ok": False,
        "error": "session_not_loaded",
        "active": False,
        "tabId": None,
    }
    assert refused["recording"] is False
    assert before["captured"] is False
    # The next Start reads storage again and finds tab 10 paused.
    assert started["reply"]["ok"] is True and started["recordingTabId"] == 10
    assert after["captured"] is False


def test_a_tab_closed_during_its_binding_write_never_becomes_the_run_tab() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB, _MAIL_TAB],
            "steps": [
                # Run 1 is stored with no tab yet.
                _sync(),
                {"op": "storageSetDelay", "ms": 60},
                # Tab 10 closes while the write binding it is in flight.
                {
                    "op": "begin",
                    "id": "bind",
                    "msg": {"type": "COPILOT_SYNC_STATE", "windowId": 1, "tabId": 10},
                    "sender": SIDE_PANEL,
                },
                {"op": "waitStorageSet"},
                {"op": "close", "tabId": 10},
                {"op": "await", "id": "bind"},
                {"op": "sleep", "ms": 150},
                {"op": "storageSetDelay", "ms": 0},
                _sync(windowId=1, tabId=40),
                {"op": "evidence", "tabId": 10},
                {"op": "evidence", "tabId": 40},
            ],
        }
    )
    r = out["results"]
    assert r[5]["activeRunTabId"] is None
    assert not any(
        m["tabId"] == 10 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    # The revoked run never binds another tab either.
    assert r[8]["activeRunTabId"] is None
    assert r[9]["captured"] is False
    assert r[10]["captured"] is False
    # The bind write landed after the close: storage still ends revoked.
    assert out["sessionStore"][_BOUND_KEY] == {"runId": "run-1", "tabId": None}
    assert out["sessionStore"]["openadapt_copilot_revoked_run"] == "run-1"


def test_a_failed_run_change_write_is_retried_with_its_popup_cleanup() -> None:
    run_2 = {"run_id": "run-2", "outcome": None, "halts": []}
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB],
            "steps": [
                _sync(windowId=1),
                {"op": "open", "tab": _POPUP_TAB},
                {"op": "host", "state": run_2},
                # Every write clearing run 1's popups fails on this poll.
                {"op": "storageSetRejects", "rejects": [{"key": _POPUPS_KEY}]},
                _sync(windowId=1),
                {"op": "storageSetRejects", "rejects": []},
                _sync(windowId=1),
            ],
        }
    )
    r = out["results"]
    assert r[1]["popups"] == [11]
    assert r[4]["activeRunTabId"] is None
    assert r[6]["activeRunTabId"] == 10
    store = out["sessionStore"]
    assert store[_POPUPS_KEY] == []
    assert store[_BOUND_KEY] == {"runId": "run-2", "tabId": 10}
    # The retry wrote the cleanup and the new run together.
    retry = [
        s
        for s in out["sessionSets"]
        if s["step"] == 6
        and (s["values"].get(_BOUND_KEY) or {}).get("runId") == "run-2"
    ]
    assert retry[0]["values"] == {
        _BOUND_KEY: {"runId": "run-2", "tabId": None},
        _LAST_RUN_KEY: None,
        _POPUPS_KEY: [],
        _COMMITTED_KEY: {"runId": "run-1", "tabId": 10},
    }
    assert store[_COMMITTED_KEY] is None
    # After a worker restart, run 1's popup is not restored for run 2.
    restarted = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": run_2,
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [_EMR_TAB, _POPUP_TAB],
            "steps": [
                _start(window_id=1),
                _sync(windowId=1),
                {"op": "evidence", "tabId": 11},
            ],
        }
    )["results"]
    assert restarted[1]["activeRunTabId"] == 10
    assert restarted[1]["popups"] == []
    assert restarted[2]["captured"] is False


def test_a_new_recording_never_adopts_a_restored_popup_of_a_previous_run() -> None:
    first = _session_after([_sync(windowId=1), {"op": "open", "tab": _POPUP_TAB}])
    assert [p["childTabId"] for p in first[_POPUPS_KEY]] == [11]
    stored_shapes = {
        # As an older version stored it: no owner, so it belongs to run 1.
        "legacy": {
            **first,
            _POPUPS_KEY: [
                {k: v for k, v in p.items() if k not in ("runId", "openedByRun")}
                for p in first[_POPUPS_KEY]
            ],
        },
        # As this version stores it: owned by run 1.
        "owned": first,
    }
    for shape, store in stored_shapes.items():
        # A restarted worker restores popup 11; a recording starts on tab 10,
        # the tab that opened it for run 1; then run 2 starts.
        out = _run(
            {
                "lastFocusedWindowId": 1,
                "hostState": {"run_id": "run-2", "outcome": None, "halts": []},
                "sessionStore": store,
                "storageGetDelayMs": 40,
                "tabs": [_EMR_TAB, _POPUP_TAB],
                "steps": [
                    _start(window_id=1),
                    {"op": "evidence", "tabId": 11},
                    _sync(windowId=1),
                    {"op": "evidence", "tabId": 11},
                ],
            }
        )
        start, before, sync, after = out["results"]
        assert start["recordingTabId"] == 10, shape
        assert before["captured"] is False, shape
        assert sync["activeRunTabId"] == 10, shape
        assert sync["popups"] == [], shape
        assert after["captured"] is False, shape
        assert out["sessionStore"][_POPUPS_KEY] == [], shape
        assert not any(
            m["tabId"] == 11 and m["type"] == "SET_RECORDING" and m["active"]
            for m in out["tabMessages"]
        ), shape
    # The popup's owner is stored with it.
    assert first[_POPUPS_KEY][0]["openedByRun"] is True
    assert first[_POPUPS_KEY][0]["runId"] == "run-1"


def test_a_popup_the_live_recording_opened_survives_a_run_change() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": None,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {"op": "open", "tab": _POPUP_TAB},
                {"op": "host", "state": RUNNING},
                _sync(windowId=1),
                {"op": "evidence", "tabId": 11},
            ],
        }
    )
    r = out["results"]
    assert r[3]["popups"] == [11]
    assert r[4]["captured"] is True
    # The recording token never reaches storage.
    assert all("recordingToken" not in p for p in out["sessionStore"][_POPUPS_KEY])


def test_a_run_tab_bound_after_recording_starts_gets_the_recording_state() -> None:
    billing_here = {**_BILLING_TAB, "windowId": 1, "active": False}
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB, billing_here],
            "steps": [
                _start(window_id=1),
                _sync(windowId=1, tabId=30),
                {"op": "evidence", "tabId": 30},
                {"op": "host", "state": None},
                _sync(windowId=1),
            ],
        }
    )
    r = out["results"]
    assert r[0]["recordingTabId"] == 10
    assert r[1]["activeRunTabId"] == 30
    assert r[2]["captured"] is True
    on_bind = [m for m in out["tabMessages"] if m["step"] == 1 and m["tabId"] == 30]
    assert {"step": 1, "tabId": 30, "type": "SET_RUN_ACTIVE", "active": True} in on_bind
    # The page's DOM listeners attach now, not after a reload.
    assert {"step": 1, "tabId": 30, "type": "SET_RECORDING", "active": True} in on_bind
    # Once the run ends, tab 30 (not the recording's tab) stops recording.
    on_end = [m for m in out["tabMessages"] if m["step"] == 4 and m["tabId"] == 30]
    assert {"step": 4, "tabId": 30, "type": "SET_RECORDING", "active": False} in on_end


_SSO = {"windowId": 3, "pendingUrl": "https://sso.example.com/login"}


def test_a_popup_opened_by_a_run_popup_while_recording_elsewhere_is_captured() -> None:
    billing_here = {**_BILLING_TAB, "windowId": 1, "active": False}
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB, billing_here],
            "steps": [
                _start(window_id=1),
                _sync(windowId=1, tabId=30),
                {"op": "open", "tab": {**_SSO, "id": 31, "openerTabId": 30}},
                {"op": "open", "tab": {**_SSO, "id": 32, "openerTabId": 31}},
                {"op": "evidence", "tabId": 32},
                {
                    "op": "host",
                    "state": {"run_id": "run-2", "outcome": None, "halts": []},
                },
                _sync(windowId=1),
                {"op": "evidence", "tabId": 32},
            ],
        }
    )
    r = out["results"]
    assert r[3]["popups"] == [31, 32]
    assert r[4]["captured"] is True
    # Both belong to run 1, so run 2 drops them although recording continues.
    assert r[6]["popups"] == []
    assert r[7]["captured"] is False


_RUN_B = {"run_id": "run-b", "outcome": None, "halts": []}
_OTHER_WINDOW_EMR = {
    "id": 20,
    "windowId": 2,
    "active": True,
    "url": "https://emr.example.com/b",
}


def _begin_sync(bind_id: str, **extra: object) -> dict:
    return {
        "op": "begin",
        "id": bind_id,
        "msg": {"type": "COPILOT_SYNC_STATE", **extra},
        "sender": SIDE_PANEL,
    }


def test_a_new_run_never_inherits_a_bind_the_previous_run_finished_late() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB, _OTHER_WINDOW_EMR, _BILLING_TAB],
            "steps": [
                # Recording elsewhere, so capture follows the run tab alone.
                _start(window_id=4),
                # Run 1 is stored with no tab yet.
                _sync(),
                {"op": "storageSetDelay", "ms": 60},
                # Run 1 starts binding tab 10 in window 1.
                _begin_sync("bind-a", windowId=1),
                {"op": "waitStorageSet"},
                # Run B polls from window 2 while that write is in flight; run
                # 1's bind lands during run B's cleanup write.
                {"op": "host", "state": _RUN_B},
                _begin_sync("change-b", windowId=2),
                {"op": "await", "id": "bind-a"},
                {"op": "await", "id": "change-b"},
                {"op": "sleep", "ms": 150},
                {"op": "storageSetDelay", "ms": 0},
                {"op": "evidence", "tabId": 10},
                {"op": "evidence", "tabId": 20},
            ],
        }
    )
    r = out["results"]
    # Run 1's superseded bind never activated tab 10.
    assert not any(
        m["tabId"] == 10 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    # Run B bound its own window's tab, never run 1's.
    assert r[8]["activeRunTabId"] == 20
    assert r[11]["captured"] is False
    assert r[12]["captured"] is True
    assert out["sessionStore"][_BOUND_KEY] == {"runId": "run-b", "tabId": 20}
    assert not any(
        s["values"].get(_BOUND_KEY) == {"runId": "run-b", "tabId": 10}
        for s in out["sessionSets"]
    )


def test_closing_a_pending_bind_never_leaves_its_revoked_run_capturing() -> None:
    # Two windows poll the same unbound run: tab 10's bind lands first, and
    # tab 20 closes while its own bind is still being written.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB, _OTHER_WINDOW_EMR, _BILLING_TAB],
            "steps": [
                # Recording elsewhere, so capture follows the run tab alone.
                _start(window_id=4),
                _sync(),
                {"op": "storageSetDelay", "ms": 60},
                _begin_sync("bind-10", windowId=1, tabId=10),
                {"op": "waitStorageSet"},
                _begin_sync("bind-20", windowId=2, tabId=20),
                {"op": "await", "id": "bind-10"},
                {"op": "close", "tabId": 20},
                {"op": "await", "id": "bind-20"},
                {"op": "sleep", "ms": 150},
                {"op": "storageSetDelay", "ms": 0},
                {"op": "evidence", "tabId": 10},
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    # The second bind for a run already binding a tab never starts, so tab 20
    # was never the run's and closing it leaves run 1 on tab 10.
    assert not any(
        s["values"].get(_BOUND_KEY) == {"runId": "run-1", "tabId": 20}
        for s in out["sessionSets"]
    )
    assert "openadapt_copilot_revoked_run" not in store
    assert r[11]["activeRunTabId"] == 10
    assert store[_BOUND_KEY] == {"runId": "run-1", "tabId": 10}
    assert r[11]["captured"] is True

    # Run 1 is on tab 10 and its popup is open; a poll rebinding it to tab 20
    # is in flight when tab 20 closes. Once the proposal naming tab 20 is
    # stored, a restarted worker would revoke the run, so the whole run is
    # revoked then (step 7), not while storage still holds it on tab 10.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB, _OTHER_WINDOW_EMR, _BILLING_TAB],
            "steps": [
                # Recording elsewhere, so capture follows the run tab alone.
                _start(window_id=4),
                _sync(windowId=1),
                {"op": "open", "tab": _POPUP_TAB},
                {"op": "storageSetDelay", "ms": 60},
                _begin_sync("bind-20", windowId=2, tabId=20),
                {"op": "waitStorageSet"},
                {"op": "close", "tabId": 20},
                {"op": "await", "id": "bind-20"},
                {"op": "sleep", "ms": 150},
                {"op": "storageSetDelay", "ms": 0},
                {"op": "evidence", "tabId": 10},
                {"op": "evidence", "tabId": 11},
                _sync(windowId=1),
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    assert r[2]["popups"] == [11]
    assert r[7]["activeRunTabId"] is None and r[7]["popups"] == []
    assert r[10]["captured"] is False
    assert r[11]["captured"] is False
    assert r[12]["activeRunTabId"] is None
    assert {"step": 7, "tabId": 10, "type": "SET_RUN_ACTIVE", "active": False} in out[
        "tabMessages"
    ]
    assert store["openadapt_copilot_revoked_run"] == "run-1"
    assert store[_BOUND_KEY] == {"runId": "run-1", "tabId": None}
    assert store[_POPUPS_KEY] == []


def test_a_recording_started_before_the_first_poll_keeps_the_run_popup() -> None:
    first = _session_after([_sync(windowId=1), {"op": "open", "tab": _POPUP_TAB}])
    assert first[_BOUND_KEY] == {"runId": "run-1", "tabId": 10}
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "sessionStore": first,
            "storageGetDelayMs": 40,
            "tabs": [_EMR_TAB, _POPUP_TAB],
            "steps": [
                _start(window_id=1),
                {"op": "evidence", "tabId": 11},
                _sync(windowId=1),
                {"op": "evidence", "tabId": 11},
            ],
        }
    )
    start, before, sync, after = out["results"]
    assert start["recordingTabId"] == 10
    # Unconfirmed until the poll: kept, but never captured.
    assert start["popups"] == [11]
    assert before["captured"] is False
    assert not any(
        m["tabId"] == 11 and m["type"] == "SET_RECORDING" and m["active"]
        for m in out["tabMessages"]
        if m["step"] < 2
    )
    # The poll confirms run 1 on tab 10: the popup is live and recording.
    assert sync["activeRunTabId"] == 10
    assert sync["popups"] == [11]
    assert after["captured"] is True
    assert {"step": 2, "tabId": 11, "type": "SET_RECORDING", "active": True} in out[
        "tabMessages"
    ]
    assert [p["childTabId"] for p in out["sessionStore"][_POPUPS_KEY]] == [11]


def test_a_revocation_whose_write_failed_is_stored_once_storage_recovers() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB],
            "steps": [
                # Run 1 is stored with no tab yet.
                _sync(),
                {"op": "storageSetDelay", "ms": 60},
                # Every binding write fails: binding tab 10, and the revocation
                # written when tab 10 closes during that bind.
                {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]},
                _begin_sync("bind-10", windowId=1, tabId=10),
                {"op": "waitStorageSet"},
                {"op": "close", "tabId": 10},
                {"op": "await", "id": "bind-10"},
                {"op": "sleep", "ms": 150},
                {"op": "storageSetDelay", "ms": 0},
                # Storage recovers; the next poll for the revoked run stores it.
                {"op": "storageSetRejects", "rejects": []},
                _sync(windowId=1),
            ],
        }
    )
    store = out["sessionStore"]
    assert out["results"][10]["activeRunTabId"] is None
    assert store["openadapt_copilot_revoked_run"] == "run-1"
    assert store[_BOUND_KEY] == {"runId": "run-1", "tabId": None}
    # A restarted worker reads run 1 as revoked: a poll from window 2 never
    # binds tab 20, while a recording runs on tab 30.
    r = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [_OTHER_WINDOW_EMR, _BILLING_TAB],
            "steps": [
                _start(window_id=4),
                _sync(windowId=2),
                {"op": "evidence", "tabId": 20},
            ],
        }
    )["results"]
    assert r[0]["recordingTabId"] == 30
    assert r[1]["activeRunTabId"] is None
    assert r[2]["captured"] is False


_NEW_TAB_PAGES = (
    {"pendingUrl": "chrome://newtab/"},
    {"url": "chrome://newtab/"},
    {"pendingUrl": "edge://newtab/"},
    {"pendingUrl": "brave://newtab/"},
    {"pendingUrl": "chrome-search://local-ntp/local-ntp.html"},
    {"pendingUrl": "about:newtab"},
    {"pendingUrl": "about:home"},
    {"pendingUrl": "chrome-extension://otherext/newtab.html"},
    {"url": "about:blank", "pendingUrl": "chrome://newtab/"},
)


@pytest.mark.parametrize("page", _NEW_TAB_PAGES)
def test_a_new_tab_opened_from_the_recorded_tab_is_not_its_popup(page: dict) -> None:
    # Chrome gives a tab opened with + or Ctrl+T the active tab as its opener.
    # The new tab is the user's own, so wherever they browse in it next (here,
    # their webmail) stays out of the recording.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {
                    "op": "open",
                    "tab": {"id": 77, "windowId": 1, "openerTabId": 10, **page},
                },
                {
                    "op": "send",
                    "msg": {"type": "CONTENT_READY"},
                    "sender": {"tab": {"id": 77, "url": "https://mail.example.org/"}},
                },
                {"op": "evidence", "tabId": 77},
            ],
        }
    )
    start, opened, ready, probe = out["results"]
    assert start["recordingTabId"] == 10
    assert 77 not in opened["popups"] and 77 not in probe["popups"]
    assert ready["reply"]["active"] is False
    assert probe["active"] is False and probe["captured"] is False
    assert not any(m["tabId"] == 77 and m["active"] for m in out["tabMessages"])


@pytest.mark.parametrize(
    "page",
    ({}, {"pendingUrl": ""}, {"pendingUrl": "about:blank"}, {"url": "about:blank"}),
)
def test_a_page_opened_popup_with_no_url_yet_is_still_captured(page: dict) -> None:
    # window.open(url) tabs open with no URL Chrome shows the extension, then
    # load their web page, which keeps window.opener.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {
                    "op": "open",
                    "tab": {"id": 77, "windowId": 3, "openerTabId": 10, **page},
                },
                {"op": "evidence", "tabId": 77},
                _update(77, status="loading", url="https://sso.example.com/login"),
                {"op": "evidence", "tabId": 77},
                _ready(77, "https://sso.example.com/login", has_opener=True),
                {"op": "evidence", "tabId": 77},
            ],
        }
    )
    _, opened, early, loaded, before_ready, ready, probe = out["results"]
    # Not captured while it could still be a tab the browser opened.
    assert opened["popups"] == [] and early["captured"] is False
    assert loaded["popups"] == [] and before_ready["captured"] is False
    assert ready["popups"] == [77] and ready["reply"]["active"] is True
    assert probe["captured"] is True


def _update(tab_id: int, *, hidden: bool = False, **change: object) -> dict:
    return {"op": "update", "tabId": tab_id, "change": change, "hidden": hidden}


def _ready(tab_id: int, url: str, *, has_opener: bool, referrer: str = "") -> dict:
    return {
        "op": "send",
        "msg": {"type": "CONTENT_READY", "hasOpener": has_opener, "referrer": referrer},
        "sender": {"tab": {"id": tab_id, "url": url}, "frameId": 0},
    }


_MAIL = "https://mail.example.test/"


def _assert_never_captured(out: dict, tab_id: int) -> None:
    for step in out["results"]:
        assert tab_id not in step["popups"]
        if step["op"] == "evidence":
            assert step["active"] is False and step["captured"] is False
        if "runActive" in step.get("reply", {}):  # CONTENT_READY replies
            assert step["reply"].get("active") is not True
            assert step["reply"].get("runActive") is not True
    assert not any(m["tabId"] == tab_id and m["active"] for m in out["tabMessages"])


def test_a_new_tab_whose_page_chrome_hides_is_not_a_popup() -> None:
    # Real Chrome, without the tabs permission: Ctrl+T gives the new tab the
    # recorded tab as opener and no URL, its new-tab page loads with no URL
    # either, then the user types their webmail's address.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {"op": "open", "tab": {"id": 77, "windowId": 1, "openerTabId": 10}},
                _update(77, status="loading"),
                _update(77, status="complete"),
                {"op": "evidence", "tabId": 77},
                _update(77, status="loading", url=_MAIL),
                _ready(77, _MAIL, has_opener=False),
                {"op": "evidence", "tabId": 77},
                _update(77, status="complete"),
                {"op": "evidence", "tabId": 77},
            ],
        }
    )
    assert out["results"][0]["recordingTabId"] == 10
    _assert_never_captured(out, 77)


def test_a_new_tab_that_shows_its_browser_page_is_never_a_popup() -> None:
    # Where Chrome does name the new-tab page, the tab is dropped at once and
    # the web page typed into it later never joins.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {"op": "open", "tab": {"id": 77, "windowId": 1, "openerTabId": 10}},
                _update(77, status="loading", url="chrome://new-tab-page/"),
                _update(77, status="loading", url=_MAIL),
                _ready(77, _MAIL, has_opener=True),
                {"op": "evidence", "tabId": 77},
            ],
        }
    )
    _assert_never_captured(out, 77)


def test_a_tracked_popup_that_loads_a_browser_page_is_evicted() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {
                    "op": "open",
                    "tab": {
                        "id": 77,
                        "windowId": 3,
                        "openerTabId": 10,
                        "pendingUrl": "https://sso.example.com/login",
                    },
                },
                {"op": "evidence", "tabId": 77},
                _update(77, url="chrome://new-tab-page/"),
                _update(77, status="loading", url=_MAIL),
                {"op": "evidence", "tabId": 77},
            ],
        }
    )
    _, opened, before, evicted, _mail, after = out["results"]
    assert opened["popups"] == [77] and before["captured"] is True
    assert evicted["popups"] == [] and after["popups"] == []
    assert after["active"] is False and after["captured"] is False
    revoked = [
        (m["type"], m.get("active"))
        for m in out["tabMessages"]
        if m["tabId"] == 77 and m["step"] == 3
    ]
    assert ("SET_RECORDING", False) in revoked
    assert ("SET_RUN_ACTIVE", False) in revoked
    assert ("COPILOT_CLEAR_HIGHLIGHTS", None) in revoked


@pytest.mark.parametrize("status", ["loading", "complete"])
def test_a_tracked_popup_that_loads_a_page_chrome_hides_is_evicted(status: str) -> None:
    # Real Chrome, without the tabs permission: a popup navigated to its
    # new-tab page reports a status change with no URL at all. The webmail
    # typed into it next is the user's own.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {
                    "op": "open",
                    "tab": {
                        "id": 77,
                        "windowId": 3,
                        "openerTabId": 10,
                        "pendingUrl": "https://sso.example.com/login",
                    },
                },
                # A title change on its web page keeps it.
                _update(77, title="Sign in"),
                {"op": "evidence", "tabId": 77},
                _update(77, hidden=True, status=status),
                _update(77, status="loading", url=_MAIL),
                _ready(77, _MAIL, has_opener=False),
                {"op": "evidence", "tabId": 77},
            ],
        }
    )
    r = out["results"]
    assert r[1]["popups"] == [77] and r[2]["popups"] == [77]
    assert r[3]["captured"] is True
    assert r[4]["popups"] == [] and r[7]["popups"] == []
    assert r[6]["reply"]["active"] is False and r[6]["reply"]["runActive"] is False
    assert r[7]["active"] is False and r[7]["captured"] is False
    revoked = [
        (m["type"], m.get("active"))
        for m in out["tabMessages"]
        if m["tabId"] == 77 and m["step"] == 4
    ]
    assert ("SET_RECORDING", False) in revoked
    assert ("SET_RUN_ACTIVE", False) in revoked
    assert ("COPILOT_CLEAR_HIGHLIGHTS", None) in revoked
    assert out["sessionStore"][_POPUPS_KEY] == []


def test_a_save_that_finishes_while_a_popup_is_admitted_is_kept() -> None:
    # A form posted into a blank named popup streams its response: the POST
    # completes after the popup's page reports in, while the opener lookup
    # that admits it is still pending.
    pay = "https://pay.example.com/api/pay"
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabsGetDelayMs": 60,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {"op": "open", "tab": {"id": 77, "windowId": 3, "openerTabId": 10}},
                {"op": "saveStart", "tabId": 77, "requestId": "r1", "url": pay},
                _update(77, status="loading", url=pay),
                {
                    "op": "begin",
                    "id": "ready",
                    "msg": {"type": "CONTENT_READY", "hasOpener": True},
                    "sender": {"tab": {"id": 77, "url": pay}, "frameId": 0},
                },
                {"op": "sleep", "ms": 20},
                {"op": "saveDone", "tabId": 77, "requestId": "r1", "url": pay},
                {"op": "await", "id": "ready"},
                {"op": "tick"},
            ],
        }
    )
    r = out["results"]
    # Held, not lost and not yet sent, while the lookup runs.
    assert r[6]["popups"] == [] and r[6]["saves"] == []
    assert r[7]["reply"]["active"] is True and r[7]["popups"] == [77]
    assert r[8]["saves"] == [pay]


def test_a_blank_popup_its_opener_navigates_is_captured() -> None:
    # window.open() with no URL loads about:blank (hidden, like a new-tab
    # page); the web page its opener then loads keeps window.opener.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {"op": "open", "tab": {"id": 77, "windowId": 3, "openerTabId": 10}},
                _update(77, status="loading"),
                _update(77, status="complete"),
                _update(77, status="loading", url="https://sso.example.com/login"),
                {"op": "evidence", "tabId": 77},
                _ready(77, "https://sso.example.com/login", has_opener=True),
                {"op": "evidence", "tabId": 77},
            ],
        }
    )
    results = out["results"]
    assert results[4]["popups"] == [] and results[5]["captured"] is False
    assert results[6]["reply"]["active"] is True
    assert results[6]["popups"] == [77]
    assert results[7]["captured"] is True


def test_a_subframe_opener_never_admits_a_new_tab() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {"op": "open", "tab": {"id": 77, "windowId": 1, "openerTabId": 10}},
                _update(77, status="complete"),
                _update(77, status="loading", url=_MAIL),
                {
                    "op": "send",
                    "msg": {"type": "CONTENT_READY", "hasOpener": True},
                    "sender": {"tab": {"id": 77, "url": _MAIL}, "frameId": 4},
                },
                _ready(77, _MAIL, has_opener=False),
                _ready(77, _MAIL, has_opener=True),
                {"op": "evidence", "tabId": 77},
            ],
        }
    )
    _assert_never_captured(out, 77)


@pytest.mark.parametrize(
    "stored",
    [{}, {"pendingUrl": "https://sso.example.com/login"}],
    ids=["blank", "named"],
)
def test_a_noopener_link_tab_that_names_its_opener_as_referrer_is_captured(
    stored: dict,
) -> None:
    # A target=_blank link (and window.open(url, '_blank', 'noopener')) has no
    # window.opener; its page names the page that opened it as referrer.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {
                    "op": "open",
                    "tab": {"id": 77, "windowId": 3, "openerTabId": 10},
                    "stored": stored,
                },
                {"op": "tick"},
                {"op": "evidence", "tabId": 77},
                _update(77, status="loading", url="https://sso.example.com/login"),
                _ready(
                    77,
                    "https://sso.example.com/login",
                    has_opener=False,
                    referrer="https://emr.example.com/",
                ),
                {"op": "evidence", "tabId": 77},
            ],
        }
    )
    r = out["results"]
    assert r[2]["popups"] == [] and r[3]["captured"] is False
    assert r[5]["popups"] == [77] and r[5]["reply"]["active"] is True
    assert r[6]["captured"] is True


@pytest.mark.parametrize(
    "referrer",
    ["", "https://mail.example.test/", "chrome://newtab/", "not a url"],
    ids=["none", "other_origin", "browser_page", "garbage"],
)
def test_a_tab_the_browser_opened_on_a_web_page_is_not_a_popup(referrer: str) -> None:
    # A bookmark or a URL typed with Alt+Enter while the recorded tab is
    # active: Chrome names the web page and gives the recorded tab as opener,
    # but the page has no window.opener and no referrer from that tab. Saves
    # it makes before its page reports in are dropped with it.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {
                    "op": "open",
                    "tab": {
                        "id": 77,
                        "windowId": 1,
                        "openerTabId": 10,
                        "pendingUrl": _MAIL,
                    },
                    "ready": {"hasOpener": False, "referrer": referrer},
                },
                {"op": "evidence", "tabId": 77},
                _update(77, status="complete", url=_MAIL),
                # A later page with an opener signal never reopens the question.
                _ready(77, _MAIL, has_opener=True),
                {"op": "evidence", "tabId": 77},
            ],
        }
    )
    assert out["results"][0]["recordingTabId"] == 10
    _assert_never_captured(out, 77)


def test_a_blank_tab_is_not_admitted_after_its_recording_ends() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {"op": "open", "tab": {"id": 77, "windowId": 3, "openerTabId": 10}},
                _stop(),
                _start(window_id=1),
                _update(77, status="loading", url="https://sso.example.com/login"),
                {"op": "evidence", "tabId": 77},
            ],
        }
    )
    _assert_never_captured(out, 77)


def test_a_restarted_worker_never_binds_a_run_stored_with_no_tab() -> None:
    # Tab 10 closes during run 1's first bind while every binding write fails,
    # the revocation included: storage keeps run 1 with no tab and no
    # revocation, the same as a run that never tried to bind.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "tabs": [_EMR_TAB],
            "steps": [
                _sync(),
                {"op": "storageSetDelay", "ms": 60},
                {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]},
                _begin_sync("bind-10", windowId=1, tabId=10),
                {"op": "waitStorageSet"},
                {"op": "close", "tabId": 10},
                {"op": "await", "id": "bind-10"},
                {"op": "sleep", "ms": 150},
            ],
        }
    )
    store = out["sessionStore"]
    assert store[_BOUND_KEY] == {"runId": "run-1", "tabId": None}
    assert "openadapt_copilot_revoked_run" not in store
    # The worker restarts before any poll could retry the revocation.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [_OTHER_WINDOW_EMR, _BILLING_TAB],
            "steps": [
                _start(window_id=4),
                _sync(windowId=2),
                {"op": "evidence", "tabId": 20},
            ],
        }
    )
    r = out["results"]
    assert r[0]["recordingTabId"] == 30
    assert r[1]["activeRunTabId"] is None
    assert r[2]["captured"] is False
    assert not any(
        m["tabId"] == 20 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    # The poll stores run 1 as revoked, so later restarts know it too.
    assert out["sessionStore"]["openadapt_copilot_revoked_run"] == "run-1"


@pytest.mark.parametrize("hidden", (True, False))
def test_a_popup_that_leaves_its_page_while_being_admitted_is_never_tracked(
    hidden: bool,
) -> None:
    # Its first page reports in and the opener lookup that admits it is still
    # running when it navigates to its new-tab page.
    if hidden:
        leave = _update(77, hidden=True, status="loading")
    else:
        leave = _update(77, status="loading", url="chrome://new-tab-page/")
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "tabsGetDelayMs": 40,
            "tabs": [_EMR_TAB],
            "steps": [
                _start(window_id=1),
                {
                    "op": "open",
                    "wait": False,
                    "tab": {
                        "id": 77,
                        "windowId": 3,
                        "openerTabId": 10,
                        "pendingUrl": "https://sso.example.com/login",
                    },
                },
                {"op": "tick"},
                leave,
                {"op": "sleep", "ms": 80},
                {"op": "evidence", "tabId": 77},
            ],
        }
    )
    _assert_never_captured(out, 77)
    assert out["sessionStore"].get(_POPUPS_KEY, []) == []


def test_a_restored_popup_that_leaves_its_page_before_load_is_dropped() -> None:
    first = _session_after([_sync(windowId=1), {"op": "open", "tab": _POPUP_TAB}])
    assert [p["childTabId"] for p in first[_POPUPS_KEY]] == [11]
    # A popup 11 opened while recording belongs to the run through 11.
    nested = {
        "id": 12,
        "windowId": 2,
        "openerTabId": 11,
        "url": "https://idp.example.com/mfa",
    }
    first[_POPUPS_KEY].append(
        {
            **first[_POPUPS_KEY][0],
            "childTabId": 12,
            "parentTabId": 11,
            "childWindowId": 2,
        }
    )
    # On the new worker popup 11 goes to its new-tab page before storage
    # loads; it and the popup it opened are not restored.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "sessionStore": first,
            "storageGetDelayMs": 40,
            "tabs": [_EMR_TAB, _POPUP_TAB, nested],
            "steps": [
                _update(11, hidden=True, status="loading"),
                {"op": "sleep", "ms": 60},
                _sync(windowId=1),
                {"op": "evidence", "tabId": 11},
                {"op": "evidence", "tabId": 12},
            ],
        }
    )
    _, _, sync, popup, child = out["results"]
    assert sync["activeRunTabId"] == 10 and sync["popups"] == []
    assert popup["captured"] is False and child["captured"] is False
    assert out["sessionStore"][_POPUPS_KEY] == []


def test_a_failed_hydration_cleanup_write_is_retried_before_a_restart() -> None:
    first = _session_after([_sync(windowId=1), {"op": "open", "tab": _POPUP_TAB}])
    assert [p["childTabId"] for p in first[_POPUPS_KEY]] == [11]
    # Popup 11 goes to its new-tab page before storage loads, and the write
    # that forgets it fails.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "sessionStore": first,
            "storageGetDelayMs": 40,
            "storageSetRejects": [{"key": _POPUPS_KEY}],
            "tabs": [_EMR_TAB, _POPUP_TAB],
            "steps": [
                _update(11, hidden=True, status="loading"),
                {"op": "sleep", "ms": 60},
                _sync(windowId=1),
                # Storage recovers; the next poll of the same run stores it.
                {"op": "storageSetRejects", "rejects": []},
                _sync(windowId=1),
            ],
        }
    )
    failed, retried = out["results"][2], out["results"][4]
    assert failed["popups"] == [] and retried["popups"] == []
    assert retried["activeRunTabId"] == 10
    store = out["sessionStore"]
    assert store[_POPUPS_KEY] == []
    # A second restart neither restores nor reactivates popup 11.
    second = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [_EMR_TAB, _POPUP_TAB],
            "steps": [
                _sync(windowId=1),
                {"op": "evidence", "tabId": 11},
            ],
        }
    )
    sync, popup = second["results"]
    assert sync["activeRunTabId"] == 10 and sync["popups"] == []
    assert popup["captured"] is False
    assert not any(m["tabId"] == 11 and m.get("active") for m in second["tabMessages"])


def test_a_run_tab_that_navigates_before_load_keeps_its_own_popup() -> None:
    # Recording tab 10 opened popup 11; the run is then bound to 11, and 11
    # opened popup 12 for the run.
    first = _session_after([_sync(windowId=1), {"op": "open", "tab": _POPUP_TAB}])
    first[_BOUND_KEY] = {"runId": "run-1", "tabId": 11}
    nested = {
        "id": 12,
        "windowId": 2,
        "openerTabId": 11,
        "url": "https://idp.example.com/mfa",
    }
    first[_POPUPS_KEY].append(
        {
            **first[_POPUPS_KEY][0],
            "childTabId": 12,
            "parentTabId": 11,
            "childWindowId": 2,
        }
    )
    # On the new worker the run tab 11 loads a hidden page before storage
    # loads: its stale popup entry goes, but its own popup 12 stays.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": RUNNING,
            "sessionStore": first,
            "storageGetDelayMs": 40,
            "tabs": [_EMR_TAB, _POPUP_TAB, nested],
            "steps": [
                _update(11, hidden=True, status="loading"),
                {"op": "sleep", "ms": 60},
                _sync(windowId=1),
                _ready(12, "https://idp.example.com/mfa", has_opener=True),
            ],
        }
    )
    _, _, sync, child = out["results"]
    assert sync["activeRunTabId"] == 11 and sync["popups"] == [12]
    assert child["reply"]["runActive"] is True
    assert any(m["tabId"] == 12 and m.get("active") is True for m in out["tabMessages"])
    assert not any(
        m["tabId"] == 12 and m.get("active") is False for m in out["tabMessages"]
    )
    assert [p["childTabId"] for p in out["sessionStore"][_POPUPS_KEY]] == [12]


# --- Caption ownership: superseded polls, revoked popups, final replay -----

_LAST_RUN_KEY = "openadapt_copilot_last_run"
_RUN_TAB = {"id": 30, "windowId": 1, "active": True, "url": "https://emr.example.com/"}

_OTHER_RUN_TAB = {
    "id": 31,
    "windowId": 1,
    "active": False,
    "url": "https://emr.example.com/",
}


def _captions(run_id: str, outcome: str | None, count: int) -> dict:
    # `count` highlights, so the harness's per-message count says whose
    # captions reached a tab.
    return {
        "run_id": run_id,
        "outcome": outcome,
        "halts": [],
        "field_highlights": [
            {"dom_selector": f"#field-{i}", "badge_state": "halt", "caption": run_id}
            for i in range(count)
        ],
    }


def _highlight_counts(out: dict, step: int, tab_id: int) -> list[int]:
    return [
        m["highlights"]
        for m in out["tabMessages"]
        if m["step"] == step
        and m["tabId"] == tab_id
        and m["type"] == "COPILOT_APPLY_HIGHLIGHTS"
    ]


def _clears(out: dict, tab_id: int) -> list[int]:
    return [
        m["step"]
        for m in out["tabMessages"]
        if m["tabId"] == tab_id and m["type"] == "COPILOT_CLEAR_HIGHLIGHTS"
    ]


def test_a_superseded_poll_never_sends_its_captions_to_the_next_runs_tab() -> None:
    # Run A's poll is still binding (its write is slow) when run B starts and
    # binds tab 30. A's poll then finishes: it must neither cache nor send A's
    # two captions; tab 30 keeps B's one, also when it reloads.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 2),
            "tabs": [_RUN_TAB],
            "steps": [
                {"op": "storageSetDelay", "ms": 80},
                {
                    "op": "begin",
                    "id": "a",
                    "msg": {"type": "COPILOT_SYNC_STATE", "windowId": 1},
                    "sender": SIDE_PANEL,
                },
                {"op": "waitStorageSet"},
                {"op": "storageSetDelay", "ms": 0},
                {"op": "host", "state": _captions("run-b", None, 1)},
                _sync(tabId=30),
                {"op": "await", "id": "a"},
                _caption_ready(30),
            ],
        }
    )
    r = out["results"]
    assert r[5]["activeRunTabId"] == 30
    assert _highlight_counts(out, 5, 30) == [1]
    assert r[6]["activeRunTabId"] == 30
    assert _highlight_counts(out, 6, 30) == []
    assert r[6]["reply"]["superseded"] is True
    assert _highlight_counts(out, 7, 30) == [1]


def test_a_revoked_popup_loses_its_caption_but_the_run_tab_keeps_final_badges() -> None:
    popup = {
        "id": 31,
        "windowId": 3,
        "openerTabId": 30,
        "url": "https://sso.example.com/login",
    }
    live = _captions("run-1", None, 1)
    # The run tab closes with the side panel shut: no poll follows, so the
    # popup itself is told to clear its caption.
    closed = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": live,
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "open", "tab": popup},
                _caption_ready(31),
                {"op": "close", "tabId": 30},
            ],
        }
    )
    r = closed["results"]
    assert r[2]["highlightedTabs"] == [31]
    assert r[3]["popups"] == []
    assert _clears(closed, 31) == [3]
    # A popup that leaves for a browser page is evicted and cleared too.
    evicted = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": live,
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "open", "tab": popup},
                _caption_ready(31),
                {"op": "update", "tabId": 31, "change": {"url": "chrome://newtab/"}},
            ],
        }
    )
    assert evicted["results"][3]["popups"] == []
    assert _clears(evicted, 31) == [3]
    # A run that finishes normally clears its popup, never its own tab.
    finished = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": live,
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "open", "tab": popup},
                {"op": "host", "state": _captions("run-1", "verified_done", 1)},
                _sync(windowId=1),
                _caption_ready(30),
            ],
        }
    )
    r = finished["results"]
    assert r[3]["highlightedTabs"] == [30]
    assert _clears(finished, 31) == [3]
    assert _clears(finished, 30) == []
    assert r[4]["highlightedTabs"] == [30]


def test_a_failed_poll_never_replays_live_captions_as_final() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-1", None, 1),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(windowId=1),
                {"op": "hostFails", "fails": True},
                _sync(windowId=1),
                # The run tab loads another page.
                _caption_ready(30),
                {"op": "hostFails", "fails": False},
                _sync(windowId=1),
            ],
        }
    )
    r = out["results"]
    assert r[0]["highlightedTabs"] == [30]
    assert r[2]["reply"]["ok"] is False and r[2]["activeRunTabId"] is None
    assert r[3]["highlightedTabs"] == []
    assert r[2]["lastRunConfirmedTerminal"] is False
    # The host is back and the run is still live: its tab gets them again.
    assert r[5]["activeRunTabId"] == 30 and r[5]["highlightedTabs"] == [30]


def _finished_run_store() -> dict:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-1", None, 1),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(windowId=1),
                {"op": "host", "state": _captions("run-1", "verified_done", 1)},
                _sync(windowId=1),
            ],
        }
    )
    final = out["results"][2]
    assert final["highlightedTabs"] == [30]
    return out["sessionStore"]


def test_final_badges_survive_a_worker_restart() -> None:
    store = _finished_run_store()
    # A restarted worker polls the same finished run: its badges stay on tab
    # 30 and a reload there shows them again.
    same = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-1", "verified_done", 1),
            "sessionStore": store,
            "tabs": [_RUN_TAB],
            "steps": [_sync(windowId=1), _caption_ready(30)],
        }
    )
    r = same["results"]
    assert r[0]["highlightedTabs"] == [30] and 30 not in r[0]["clearedTabs"]
    assert r[1]["highlightedTabs"] == [30]
    assert r[0]["lastRunTabId"] == 30 and r[0]["lastRunConfirmedTerminal"] is True
    assert store[_LAST_RUN_KEY] == {
        "runId": "run-1",
        "tabId": 30,
        "confirmedTerminal": True,
    }
    # A new run clears them.
    new_run = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-2", "verified_done", 1),
            "sessionStore": store,
            "tabs": [_RUN_TAB],
            "steps": [_sync(windowId=1), _caption_ready(30)],
        }
    )
    r = new_run["results"]
    assert r[0]["highlightedTabs"] == [] and r[0]["clearedTabs"] == [30]
    assert r[0]["lastRunTabId"] is None
    assert r[1]["highlightedTabs"] == []
    assert new_run["sessionStore"][_LAST_RUN_KEY] is None
    # Closing the tab, even before storage loads, forgets it.
    closed = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-1", "verified_done", 1),
            "sessionStore": store,
            "storageGetFailures": 1,
            "tabs": [
                _RUN_TAB,
                {
                    "id": 40,
                    "windowId": 1,
                    "active": False,
                    "url": "https://emr.example.com/",
                },
            ],
            "steps": [{"op": "close", "tabId": 30}, _sync(windowId=1)],
        }
    )
    r = closed["results"]
    assert r[1]["lastRunTabId"] is None and r[1]["highlightedTabs"] == []
    assert closed["sessionStore"][_LAST_RUN_KEY] is None


def test_an_older_live_poll_never_overwrites_the_same_runs_final_captions() -> None:
    # Poll 1 for run A is still writing its tab binding when poll 2 binds A
    # to tab 30 and poll 3 reports A finished. Poll 1 then resumes with the
    # same run ID and run change: its two live captions must not replace the
    # one final caption on tab 30, also when the tab reloads.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 2),
            "tabs": [_RUN_TAB],
            "steps": [
                # Run A is known but bound to no tab yet.
                _sync(),
                {"op": "storageSetDelay", "ms": 80},
                {
                    "op": "begin",
                    "id": "p1",
                    "msg": {"type": "COPILOT_SYNC_STATE", "tabId": 30},
                    "sender": SIDE_PANEL,
                },
                {"op": "waitStorageSet"},
                {"op": "storageSetDelay", "ms": 0},
                _sync(tabId=30),
                {"op": "host", "state": _captions("run-a", "verified_done", 1)},
                _sync(windowId=1),
                {"op": "await", "id": "p1"},
                _caption_ready(30),
            ],
        }
    )
    r = out["results"]
    assert _highlight_counts(out, 5, 30) == [2]
    assert _highlight_counts(out, 7, 30) == [1]
    assert r[7]["lastRunConfirmedTerminal"] is True
    assert r[8]["reply"]["superseded"] is True
    assert _highlight_counts(out, 8, 30) == []
    assert r[8]["lastRunConfirmedTerminal"] is True
    assert _highlight_counts(out, 9, 30) == [1]


def test_a_recording_popup_loses_the_runs_captions_when_the_run_tab_closes() -> None:
    # Popup 31, opened for the run on tab 30, then starts a recording of its
    # own. Tab 30 closes: 31 leaves the run, so its captions clear, but it
    # keeps recording.
    popup = {
        "id": 31,
        "windowId": 3,
        "active": True,
        "openerTabId": 30,
        "url": "https://sso.example.com/login",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-1", None, 1),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "open", "tab": popup},
                _start(window_id=3),
                {"op": "close", "tabId": 30},
                {"op": "evidence", "tabId": 31},
            ],
        }
    )
    r = out["results"]
    assert r[2]["recording"] is True and r[2]["recordingTabId"] == 31
    assert r[3]["popups"] == []
    assert _clears(out, 31) == [3]
    assert r[3]["recording"] is True and r[3]["recordingTabId"] == 31
    assert not any(
        m["tabId"] == 31 and m["type"] == "SET_RECORDING" and m["active"] is False
        for m in out["tabMessages"]
    )
    assert r[4]["captured"] is True


def test_a_restart_sends_final_captions_to_the_stored_run_tab() -> None:
    # The stored binding says run A moved to tab 31 but the last-run record,
    # from an older write, still says 30. The binding wins after a restart.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", "verified_done", 1),
            "sessionStore": {
                _BOUND_KEY: {"runId": "run-a", "tabId": 31},
                _LAST_RUN_KEY: {
                    "runId": "run-a",
                    "tabId": 30,
                    "confirmedTerminal": False,
                },
            },
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [_sync(windowId=1), _caption_ready(31), _caption_ready(30)],
        }
    )
    r = out["results"]
    assert r[0]["highlightedTabs"] == [31] and r[0]["lastRunTabId"] == 31
    assert r[1]["highlightedTabs"] == [31]
    assert r[2]["highlightedTabs"] == []


def test_the_last_run_tab_is_stored_with_the_binding() -> None:
    # Rebinding run A from tab 30 to 31 fails only where 31 would be stored as
    # the last-run tab: the binding and the last-run tab still agree.
    first = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {
                    "op": "storageSetRejects",
                    "rejects": [{"key": _LAST_RUN_KEY, "tabId": 31}],
                },
                _sync(tabId=31),
            ],
        }
    )
    store = first["sessionStore"]
    assert store[_BOUND_KEY]["tabId"] == store[_LAST_RUN_KEY]["tabId"]
    # A restarted worker sends A's final captions to that same tab.
    restarted = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", "verified_done", 1),
            "sessionStore": store,
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [_sync(windowId=1)],
        }
    )
    assert restarted["results"][0]["highlightedTabs"] == [store[_BOUND_KEY]["tabId"]]
    # A failed write of the confirmed finish is retried by the next poll.
    retried = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "host", "state": _captions("run-a", "verified_done", 1)},
                {"op": "storageSetRejects", "rejects": [{"key": _LAST_RUN_KEY}]},
                _sync(windowId=1),
                {"op": "storageSetRejects", "rejects": []},
                _sync(windowId=1),
            ],
        }
    )
    assert retried["results"][3]["lastRunConfirmedTerminal"] is True
    assert retried["sessionStore"][_LAST_RUN_KEY] == {
        "runId": "run-a",
        "tabId": 30,
        "confirmedTerminal": True,
    }


def test_a_revoked_run_never_gets_final_captions() -> None:
    # Run A on tab 30 is being rebound to 31 when 31 closes: once the
    # proposal naming 31 is stored (step 6), A is revoked and tab 30 cleared.
    # A later verified_done poll for A shows its final captions nowhere, also
    # when tab 30 reloads.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 80},
                {
                    "op": "begin",
                    "id": "rebind",
                    "msg": {"type": "COPILOT_SYNC_STATE", "tabId": 31},
                    "sender": SIDE_PANEL,
                },
                {"op": "waitStorageSet"},
                {"op": "close", "tabId": 31},
                {"op": "storageSetDelay", "ms": 0},
                {"op": "await", "id": "rebind"},
                {"op": "sleep", "ms": 100},
                {"op": "host", "state": _captions("run-a", "verified_done", 1)},
                _sync(windowId=1),
                _caption_ready(30),
            ],
        }
    )
    r = out["results"]
    assert r[6]["activeRunTabId"] is None
    assert r[6]["lastRunTabId"] is None
    assert r[9]["highlightedTabs"] == [] and r[9]["lastRunConfirmedTerminal"] is False
    assert r[10]["highlightedTabs"] == []
    assert out["sessionStore"]["openadapt_copilot_revoked_run"] == "run-a"
    assert out["sessionStore"][_LAST_RUN_KEY] is None


def test_a_failed_poll_keeps_a_confirmed_finish_on_its_tab() -> None:
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-1", None, 1),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(windowId=1),
                {"op": "host", "state": _captions("run-1", "verified_done", 1)},
                _sync(windowId=1),
                {"op": "hostFails", "fails": True},
                _sync(windowId=1),
                _caption_ready(30),
            ],
        }
    )
    r = out["results"]
    assert r[2]["lastRunConfirmedTerminal"] is True
    assert r[4]["reply"]["ok"] is False
    assert r[4]["lastRunTabId"] == 30 and r[4]["lastRunConfirmedTerminal"] is True
    assert r[5]["highlightedTabs"] == [30]
    assert out["sessionStore"][_LAST_RUN_KEY]["confirmedTerminal"] is True


def _begin_poll(poll_id: str, **extra: object) -> dict:
    return {
        "op": "begin",
        "id": poll_id,
        "msg": {"type": "COPILOT_SYNC_STATE", **extra},
        "sender": SIDE_PANEL,
    }


def _final_caption_tabs(store: dict, run_id: str) -> list[int]:
    # A restarted worker polls the finished run: which tabs get its captions.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions(run_id, "verified_done", 1),
            "sessionStore": store,
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [_sync(windowId=1)],
        }
    )
    return out["results"][0]["highlightedTabs"]


def test_a_failed_corrective_write_is_retried_with_the_whole_run_state() -> None:
    # Run A on tab 30 is being rebound to 31 (a slow write) when a poll
    # fails, so A stays on 30. The rebind's write lands anyway and the write
    # putting 30 back fails. The next poll stores the binding and the last-run
    # tab together, both 30, never a binding to 31 beside a last-run tab of 30.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 80},
                _begin_poll("rebind", tabId=31),
                {"op": "waitStorageSet"},
                {"op": "storageSetDelay", "ms": 0},
                {"op": "hostFails", "fails": True},
                _sync(windowId=1),
                {
                    "op": "storageSetRejects",
                    "rejects": [{"key": _BOUND_KEY, "tabId": 30}],
                },
                {"op": "await", "id": "rebind"},
                {"op": "sleep", "ms": 100},
                {"op": "storageSetRejects", "rejects": []},
                {"op": "hostFails", "fails": False},
                _sync(windowId=1),
            ],
        }
    )
    store = out["sessionStore"]
    assert out["results"][12]["activeRunTabId"] == 30
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    assert store[_LAST_RUN_KEY]["tabId"] == 30
    assert _final_caption_tabs(store, "run-a") == [30]


def test_a_superseded_runs_late_write_never_replaces_the_next_runs_binding() -> None:
    # Run A's first write is slow; run B starts and binds tab 31 meanwhile.
    # A's write lands last, but storage ends with B on 31, so a restarted
    # worker shows B's final captions there.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 2),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                {"op": "storageSetDelay", "ms": 80},
                _begin_poll("a", windowId=1),
                {"op": "waitStorageSet"},
                {"op": "storageSetDelay", "ms": 0},
                {"op": "host", "state": _captions("run-b", None, 1)},
                _sync(tabId=31),
                {"op": "await", "id": "a"},
                {"op": "sleep", "ms": 100},
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    assert r[5]["activeRunTabId"] == 31
    assert r[6]["reply"]["superseded"] is True
    assert store[_BOUND_KEY] == {"runId": "run-b", "tabId": 31}
    assert store[_LAST_RUN_KEY] == {
        "runId": "run-b",
        "tabId": 31,
        "confirmedTerminal": False,
    }
    assert _final_caption_tabs(store, "run-b") == [31]


def test_an_older_polls_rebind_never_lands_over_a_newer_polls_tab() -> None:
    # Run A on tab 30: an older poll's rebind to 31 is still being written
    # when a newer poll keeps A on 30. The older write never makes 31 the run
    # tab, and storage is put back to 30.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 80},
                _begin_poll("older", tabId=31),
                {"op": "waitStorageSet"},
                {"op": "storageSetDelay", "ms": 0},
                _sync(tabId=30),
                {"op": "await", "id": "older"},
                {"op": "sleep", "ms": 100},
                _caption_ready(31),
                _caption_ready(30),
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    assert r[6]["reply"]["superseded"] is True
    assert r[6]["activeRunTabId"] == 30 and r[7]["activeRunTabId"] == 30
    assert not any(
        m["tabId"] == 31 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    assert r[8]["highlightedTabs"] == [] and r[9]["highlightedTabs"] == [30]
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    assert store[_LAST_RUN_KEY]["tabId"] == 30


def test_closing_the_run_tab_clears_every_run_popup_a_recording_keeps() -> None:
    # Popup 31, opened for the run on tab 30, starts a recording and opens
    # popup 32. Both show the run's two captions. Tab 30 closes: both lose
    # them, and both keep recording.
    popup = {
        "id": 31,
        "windowId": 3,
        "active": True,
        "openerTabId": 30,
        "url": "https://sso.example.com/login",
    }
    child = {
        "id": 32,
        "windowId": 4,
        "active": True,
        "openerTabId": 31,
        "url": "https://sso.example.com/mfa",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-1", None, 2),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "open", "tab": popup},
                _start(window_id=3),
                {"op": "open", "tab": child},
                _sync(windowId=1),
                {"op": "close", "tabId": 30},
                {"op": "evidence", "tabId": 31},
                {"op": "evidence", "tabId": 32},
            ],
        }
    )
    r = out["results"]
    assert r[2]["recordingTabId"] == 31
    assert _highlight_counts(out, 4, 31) == [2]
    assert _highlight_counts(out, 4, 32) == [2]
    assert _clears(out, 31) == [5]
    assert _clears(out, 32) == [5]
    assert r[5]["recording"] is True and r[5]["recordingTabId"] == 31
    assert r[6]["captured"] is True
    assert r[7]["captured"] is True


def test_a_revoked_runs_surviving_tab_clears_its_captions() -> None:
    # Tab 30 shows run A's two captions while A is being rebound to 31; 31
    # closes mid-write, revoking A once the proposal naming 31 is stored (step
    # 6). Tab 30 stays open and loses its captions, not only the run.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 2),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 80},
                _begin_poll("rebind", tabId=31),
                {"op": "waitStorageSet"},
                {"op": "close", "tabId": 31},
                {"op": "storageSetDelay", "ms": 0},
                {"op": "await", "id": "rebind"},
            ],
        }
    )
    assert _highlight_counts(out, 0, 30) == [2]
    assert out["results"][6]["activeRunTabId"] is None
    assert {"step": 6, "tabId": 30, "type": "SET_RUN_ACTIVE", "active": False} in out[
        "tabMessages"
    ]
    assert _clears(out, 30) == [6]
    assert _clears(out, 31) == []


def test_a_poll_overtaken_while_tabs_acknowledge_its_captions_is_superseded() -> None:
    # Poll 1's live captions are still being acknowledged when poll 2 reports
    # the run finished. Poll 1 then reports nothing as current.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 2),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "tabSendDelay", "ms": 100},
                _begin_poll("p1", windowId=1),
                {"op": "sleep", "ms": 20},
                {"op": "tabSendDelay", "ms": 0},
                {"op": "host", "state": _captions("run-a", "verified_done", 1)},
                _sync(windowId=1),
                {"op": "await", "id": "p1"},
            ],
        }
    )
    r = out["results"]
    # Poll 1 broadcast its two captions during the sleep.
    assert _highlight_counts(out, 3, 30) == [2]
    assert r[6]["reply"]["ok"] is True and "superseded" not in r[6]["reply"]
    assert r[6]["reply"]["state"]["outcome"] == "verified_done"
    assert r[7]["reply"]["superseded"] is True
    assert r[7]["lastRunConfirmedTerminal"] is True


def test_an_unrelated_tab_closed_during_a_run_change_never_restores_the_old_binding() -> (
    None
):
    # Run A is on tab 30. Run B is polled from window 2, which has no web tab,
    # while B's write is slow; unrelated tab 31 closes meanwhile. Storage ends
    # with B unbound, never A on 30, so a restarted worker never binds B there.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 80},
                {"op": "host", "state": _captions("run-b", None, 1)},
                _begin_poll("b", windowId=2),
                {"op": "waitStorageSet"},
                {"op": "close", "tabId": 31},
                {"op": "await", "id": "b"},
                {"op": "sleep", "ms": 200},
            ],
        }
    )
    store = out["sessionStore"]
    assert out["results"][6]["activeRunTabId"] is None
    assert store[_BOUND_KEY] == {"runId": "run-b", "tabId": None}
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-b", None, 1),
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [_RUN_TAB],
            "steps": [_sync(windowId=2), _sync(windowId=2)],
        }
    )
    r = out["results"]
    assert r[0]["activeRunTabId"] is None and r[1]["activeRunTabId"] is None
    assert not any(
        m["tabId"] == 30 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    assert out["sessionStore"][_BOUND_KEY]["tabId"] is None


def test_a_rebind_never_lands_once_a_newer_poll_has_started() -> None:
    # Run A on tab 30: poll 1's rebind to 31 is slow to write. Poll 2 starts
    # and waits for the host past that write. Poll 1 never makes 31 the run
    # tab, and storage is put back to 30.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 80},
                _begin_poll("p1", tabId=31),
                {"op": "waitStorageSet"},
                {"op": "storageSetDelay", "ms": 0},
                {"op": "hostDelay", "ms": 160},
                _begin_poll("p2", tabId=30),
                {"op": "await", "id": "p1"},
                {"op": "await", "id": "p2"},
                {"op": "sleep", "ms": 100},
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    assert r[7]["reply"]["superseded"] is True
    assert r[7]["activeRunTabId"] == 30 and r[8]["activeRunTabId"] == 30
    assert not any(
        m["tabId"] == 31 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    assert store[_LAST_RUN_KEY]["tabId"] == 30


def test_a_superseded_rebind_never_takes_over_from_a_newer_polls_rebind() -> None:
    # Run A on tab 30: poll 1's rebind to 31 is slow to write. Poll 2 asks
    # for tab 32 and finishes first. Poll 1 is superseded: 31 never becomes
    # the run tab, and A stays on 32 in memory and in storage.
    third = {
        "id": 32,
        "windowId": 1,
        "active": False,
        "url": "https://emr.example.com/",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB, third],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 80},
                _begin_poll("p1", tabId=31),
                {"op": "waitStorageSet"},
                {"op": "storageSetDelay", "ms": 0},
                _begin_poll("p2", tabId=32),
                {"op": "await", "id": "p2"},
                {"op": "await", "id": "p1"},
                {"op": "sleep", "ms": 100},
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    assert r[6]["reply"].get("superseded") is not True
    assert r[6]["activeRunTabId"] == 32
    assert r[7]["reply"]["superseded"] is True
    assert r[7]["activeRunTabId"] == 32 and r[8]["activeRunTabId"] == 32
    assert not any(
        m["tabId"] == 31 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 32}
    assert store[_LAST_RUN_KEY]["tabId"] == 32


def test_a_late_run_change_never_erases_a_binding_a_newer_poll_confirmed() -> None:
    # Run A on tab 30. A poll from window 2 sees run B, but B's write is slow.
    # Meanwhile the host reports A again and a newer poll from window 3 keeps
    # A on 30. B's write landing late changes nothing: A stays on 30, and the
    # next poll from window 3 never binds A to tab 32 there.
    window3 = {
        "id": 32,
        "windowId": 3,
        "active": True,
        "url": "https://emr.example.com/",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, window3],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 100},
                {"op": "host", "state": _captions("run-b", None, 1)},
                _begin_poll("old", windowId=2),
                {"op": "waitStorageSet"},
                {"op": "storageSetDelay", "ms": 0},
                {"op": "host", "state": _captions("run-a", None, 1)},
                _sync(windowId=3),
                {"op": "await", "id": "old"},
                {"op": "sleep", "ms": 30},
                _sync(windowId=3),
            ],
        }
    )
    r = out["results"]
    assert r[7]["activeRunTabId"] == 30 and 30 in r[7]["highlightedTabs"]
    assert r[8]["reply"]["superseded"] is True
    assert r[9]["activeRunTabId"] == 30
    assert out["sessionStore"][_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    assert r[10]["activeRunTabId"] == 30
    assert not any(
        m["tabId"] == 32 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    assert out["sessionStore"][_BOUND_KEY] == {"runId": "run-a", "tabId": 30}


def test_a_restart_after_a_superseded_run_change_keeps_the_committed_binding() -> None:
    # Run A is on tab 30. A poll from window 2 sees run B, and B's write is
    # slow. Meanwhile storage starts rejecting every run state write, and a
    # newer poll from window 3 keeps A on 30. B's write lands, B's poll is
    # superseded and its corrective write fails: storage still holds B.
    window3 = {
        "id": 32,
        "windowId": 3,
        "active": True,
        "url": "https://emr.example.com/",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, window3],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 160},
                {"op": "host", "state": _captions("run-b", None, 1)},
                _begin_poll("old", windowId=2),
                # Writes are stored in order: B's write starts once the poll's
                # earlier write has landed.
                {"op": "waitStorageSet", "count": 2},
                {"op": "storageSetDelay", "ms": 0},
                {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]},
                {"op": "host", "state": _captions("run-a", None, 1)},
                _sync(windowId=3),
                {"op": "await", "id": "old"},
                {"op": "sleep", "ms": 200},
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    assert r[8]["activeRunTabId"] == 30
    assert r[9]["reply"]["superseded"] is True
    assert store[_BOUND_KEY] == {"runId": "run-b", "tabId": None}
    # A restarted worker knows B was never taken: A is still on tab 30, so a
    # poll for A from window 3 never binds, highlights or records tab 32.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [_RUN_TAB, window3],
            "steps": [
                _start(window_id=1),
                _sync(windowId=3),
                {"op": "evidence", "tabId": 32},
            ],
        }
    )
    r = out["results"]
    assert r[1]["activeRunTabId"] == 30
    assert 30 in r[1]["highlightedTabs"] and 32 not in r[1]["highlightedTabs"]
    assert r[2]["captured"] is False
    assert not any(
        m["tabId"] == 32 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    assert out["sessionStore"][_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    assert out["sessionStore"][_LAST_RUN_KEY]["tabId"] == 30
    assert out["sessionStore"].get(_COMMITTED_KEY) is None

    # Its tab closed while the worker was stopped: A is revoked, never bound to
    # tab 32.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [_RUN_TAB, window3],
            "steps": [
                {"op": "close", "tabId": 30},
                _start(window_id=3),
                _sync(windowId=3),
            ],
        }
    )
    r = out["results"]
    assert r[2]["activeRunTabId"] is None
    assert not any(
        m["tabId"] == 32 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    assert out["sessionStore"]["openadapt_copilot_revoked_run"] == "run-a"

    # Its tab was already gone when the worker started, with no close event
    # for it: A is revoked all the same, never bound to tab 32.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [window3],
            "steps": [_start(window_id=3), _sync(windowId=3)],
        }
    )
    r = out["results"]
    assert r[1]["activeRunTabId"] is None
    assert not any(
        m["tabId"] == 32 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    assert out["sessionStore"]["openadapt_copilot_revoked_run"] == "run-a"


def test_a_restart_after_a_superseded_rebind_keeps_the_committed_tab() -> None:
    # Run A on tab 30: poll 1's rebind to 31 is slow to write, then storage
    # starts rejecting every run state write and poll 2 keeps A on 30. Poll 1's
    # write lands, and its corrective write fails: storage still names 31.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 80},
                _begin_poll("p1", tabId=31),
                {"op": "waitStorageSet"},
                {"op": "storageSetDelay", "ms": 0},
                {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]},
                {"op": "hostDelay", "ms": 160},
                _begin_poll("p2", tabId=30),
                {"op": "await", "id": "p1"},
                {"op": "await", "id": "p2"},
                {"op": "sleep", "ms": 100},
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    assert r[8]["reply"]["superseded"] is True
    assert r[9]["activeRunTabId"] == 30
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
    # A restarted worker keeps A on tab 30, never on the superseded 31.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _start(window_id=1),
                _sync(windowId=1),
                {"op": "evidence", "tabId": 31},
            ],
        }
    )
    r = out["results"]
    assert r[1]["activeRunTabId"] == 30
    assert 31 not in r[1]["highlightedTabs"]
    assert r[2]["captured"] is False
    assert not any(
        m["tabId"] == 31 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    assert out["sessionStore"][_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    assert out["sessionStore"].get(_COMMITTED_KEY) is None


def test_a_rebind_activates_its_tab_only_once_a_restart_would_keep_it() -> None:
    # Run A on tab 30 is rebound to 31. The write proposing 31 is stored, with
    # 30 still the binding in force, but the write making 31 the binding in
    # force fails. A stays on 30, as a restarted worker would read it.
    steps = [
        _sync(tabId=30),
        {"op": "storageSetDelay", "ms": 80},
        _begin_poll("p1", tabId=31),
        {"op": "waitStorageSet"},
        {"op": "storageSetDelay", "ms": 0},
        {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]},
        {"op": "await", "id": "p1"},
        {"op": "sleep", "ms": 50},
    ]
    scenario = {
        "lastFocusedWindowId": 1,
        "hostState": _captions("run-a", None, 1),
        "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
        "steps": steps,
    }
    out = _run(scenario)
    r = out["results"]
    store = out["sessionStore"]
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
    assert store[_COMMITTED_KEY] == {"runId": "run-a", "tabId": 30}
    assert r[6]["activeRunTabId"] == 30 and r[7]["activeRunTabId"] == 30
    assert not any(
        m["tabId"] == 31 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    # A restarted worker agrees: A is on tab 30.
    restarted = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [_sync(windowId=1)],
        }
    )
    assert restarted["results"][0]["activeRunTabId"] == 30
    assert restarted["sessionStore"][_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    # Once storage recovers, the next poll stores A on 30 as the binding in
    # force.
    recovered = _run(
        dict(
            scenario,
            steps=steps + [{"op": "storageSetRejects", "rejects": []}, _sync(tabId=30)],
        )
    )
    assert recovered["results"][9]["activeRunTabId"] == 30
    assert recovered["sessionStore"][_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    assert recovered["sessionStore"][_COMMITTED_KEY] is None


def test_a_late_run_change_proposal_never_erases_a_newer_committed_binding() -> None:
    # Run A on tab 30. Poll 1 sees run B, and its write is slow. Poll 2, from
    # window 2, binds B to tab 31. Every run state write then fails. Writes
    # are stored in the order issued, so poll 1's proposal (A still in force)
    # never lands after poll 2's binding: a restarted worker keeps B on 31,
    # and a poll from window 3 never moves B to tab 32.
    window2 = {
        "id": 31,
        "windowId": 2,
        "active": True,
        "url": "https://emr.example.com/",
    }
    window3 = {
        "id": 32,
        "windowId": 3,
        "active": True,
        "url": "https://emr.example.com/",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, window2, window3],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 100},
                {"op": "host", "state": _captions("run-b", None, 1)},
                _begin_poll("p1", windowId=2),
                {"op": "waitStorageSet"},
                {"op": "storageSetDelay", "ms": 0},
                _begin_poll("p2", windowId=2),
                {"op": "await", "id": "p2"},
                {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]},
                {"op": "await", "id": "p1"},
                {"op": "sleep", "ms": 150},
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    assert r[7]["activeRunTabId"] == 31
    assert r[9]["reply"]["superseded"] is True
    assert store[_BOUND_KEY] == {"runId": "run-b", "tabId": 31}
    assert store.get(_COMMITTED_KEY) is None
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-b", None, 1),
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [_RUN_TAB, window2, window3],
            "steps": [_sync(windowId=3), {"op": "evidence", "tabId": 32}],
        }
    )
    r = out["results"]
    assert r[0]["activeRunTabId"] == 31
    assert 32 not in r[0]["highlightedTabs"]
    assert r[1]["captured"] is False
    assert not any(
        m["tabId"] == 32 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    assert out["sessionStore"][_BOUND_KEY] == {"runId": "run-b", "tabId": 31}


def test_a_restart_never_reactivates_a_closed_run_tab_or_its_popup() -> None:
    # Run A on tab 30 opens popup 35. Tab 30 closes while every run state
    # write fails, so storage still binds A to 30 with popup 35. The worker
    # restarts after tab 30 is gone, and sees no close event for it: A is
    # revoked, and popup 35 never comes back into run scope.
    popup = {
        "id": 35,
        "windowId": 4,
        "openerTabId": 30,
        "url": "https://idp.example.com/",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "open", "tab": popup},
                {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]},
                {"op": "close", "tabId": 30},
            ],
        }
    )
    assert out["results"][1]["popups"] == [35]
    store = out["sessionStore"]
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    assert [p["childTabId"] for p in store[_POPUPS_KEY]] == [35]
    assert "openadapt_copilot_revoked_run" not in store
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [popup],
            "steps": [
                _sync(windowId=1),
                _caption_ready(35),
                {"op": "evidence", "tabId": 35},
            ],
        }
    )
    r = out["results"]
    assert r[0]["activeRunTabId"] is None
    assert r[0]["popups"] == []
    assert 35 not in r[0]["highlightedTabs"] and 35 not in r[1]["highlightedTabs"]
    assert r[2]["captured"] is False
    assert not any(
        m["tabId"] in (30, 35) and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    store = out["sessionStore"]
    assert store["openadapt_copilot_revoked_run"] == "run-a"
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": None}
    assert store[_POPUPS_KEY] == []


def test_closing_a_superseded_rebinds_tab_never_revokes_the_newer_binding() -> None:
    # Run A on tab 30: poll 1's rebind to 31 is slow to write. Poll 2 binds A
    # to tab 32 first, then tab 31 closes before poll 1's write settles. Poll
    # 1's bind could never land, so its tab closing leaves A on 32.
    third = {
        "id": 32,
        "windowId": 1,
        "active": False,
        "url": "https://emr.example.com/",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB, third],
            "steps": [
                _start(window_id=1),
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 80},
                _begin_poll("p1", tabId=31),
                {"op": "waitStorageSet"},
                {"op": "storageSetDelay", "ms": 0},
                _begin_poll("p2", tabId=32),
                {"op": "await", "id": "p2"},
                {"op": "close", "tabId": 31},
                {"op": "await", "id": "p1"},
                {"op": "sleep", "ms": 100},
                _sync(tabId=32),
                {"op": "evidence", "tabId": 32},
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    assert r[7]["activeRunTabId"] == 32
    assert r[9]["reply"]["superseded"] is True
    assert r[9]["activeRunTabId"] == 32
    assert r[11]["activeRunTabId"] == 32
    assert r[12]["captured"] is True
    assert "openadapt_copilot_revoked_run" not in store
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 32}
    assert store.get(_COMMITTED_KEY) is None


def test_a_run_popup_that_loads_a_browser_page_clears_its_recorded_childs_captions() -> (
    None
):
    # Popup 41, opened for the run on tab 30, starts a recording and opens
    # popup 42. Both show the run's two captions. 41 goes to a browser page:
    # both lose them, and 42 stays tracked for the recording.
    popup = {
        "id": 41,
        "windowId": 3,
        "active": True,
        "openerTabId": 30,
        "url": "https://sso.example.com/login",
    }
    child = {
        "id": 42,
        "windowId": 4,
        "active": True,
        "openerTabId": 41,
        "url": "https://sso.example.com/mfa",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-1", None, 2),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "open", "tab": popup},
                _start(window_id=3),
                {"op": "open", "tab": child},
                _sync(windowId=1),
                _update(41, url="chrome://settings/"),
                {"op": "evidence", "tabId": 42},
            ],
        }
    )
    r = out["results"]
    assert r[2]["recordingTabId"] == 41
    assert _highlight_counts(out, 4, 41) == [2]
    assert _highlight_counts(out, 4, 42) == [2]
    assert _clears(out, 41) == [5]
    assert _clears(out, 42) == [5]
    assert 42 in r[5]["popups"]
    assert r[6]["captured"] is True


def _rebind_closing_the_old_tab(commit_fails: bool, closed_tab: int = 30) -> dict:
    # Run A on tab 30 is rebound to 31. The proposal (30 still in force)
    # lands; tab 30 (or `closed_tab`) closes while the commit (31 in force)
    # is being written, and the commit lands or fails as asked. Every later
    # write fails.
    steps = [
        _sync(tabId=30),
        {"op": "storageSetDelay", "ms": 80},
        _begin_poll("p1", tabId=31),
        {"op": "waitStorageSet"},
    ]
    if commit_fails:
        steps.append({"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]})
    else:
        steps.append({"op": "tick"})
    steps += [
        # The proposal has landed; the commit is in flight.
        {"op": "sleep", "ms": 110},
        {"op": "close", "tabId": closed_tab},
        {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]},
        {"op": "await", "id": "p1"},
        {"op": "sleep", "ms": 200},
    ]
    return _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": steps,
        }
    )


def _restarted_run_tab(
    store: dict, tabs: list[dict] | None = None
) -> tuple[int | None, list[dict]]:
    # A worker restarted with tab 30 gone and tab 31 open (or `tabs`) polls
    # run A.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [_OTHER_RUN_TAB] if tabs is None else tabs,
            "steps": [_sync(windowId=1)],
        }
    )
    return out["results"][0]["activeRunTabId"], out["tabMessages"]


def test_closing_the_old_tab_during_a_rebind_commit_agrees_with_a_restart() -> None:
    # The commit making 31 the binding in force is stored: A moved to 31, so
    # its old tab closing leaves A on 31, live and after a restart alike.
    out = _rebind_closing_the_old_tab(commit_fails=False)
    r = out["results"]
    store = out["sessionStore"]
    assert any(
        s["values"].get(_COMMITTED_KEY) == {"runId": "run-a", "tabId": 30}
        and s["values"][_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
        for s in out["sessionSets"]
    )
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
    assert store[_COMMITTED_KEY] is None
    assert "openadapt_copilot_revoked_run" not in store
    assert r[8]["activeRunTabId"] == 31 and r[9]["activeRunTabId"] == 31
    tab, messages = _restarted_run_tab(store)
    assert tab == 31
    assert any(
        m["tabId"] == 31 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in messages
    )

    # The commit fails: storage still binds A to the closed tab 30, so A is
    # revoked, live and after a restart alike, and never revived on 31.
    out = _rebind_closing_the_old_tab(commit_fails=True)
    r = out["results"]
    store = out["sessionStore"]
    assert store[_COMMITTED_KEY] == {"runId": "run-a", "tabId": 30}
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
    assert r[8]["activeRunTabId"] is None and r[9]["activeRunTabId"] is None
    assert not any(
        m["tabId"] == 31 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    tab, messages = _restarted_run_tab(store)
    assert tab is None
    assert not any(
        m["tabId"] == 31 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in messages
    )


def test_closing_the_proposed_tab_during_a_rebind_commit_agrees_with_a_restart() -> (
    None
):
    # Run A on tab 30 is being rebound to 31: the proposal (31 proposed, 30
    # in force) is stored, and 31 closes while the commit is being written.
    # The commit and the revocation both fail, so storage still names 30 as
    # the tab in force. A worker restarted with 30 open revokes A, as the
    # live worker did, and never revives it on 30.
    out = _rebind_closing_the_old_tab(commit_fails=True, closed_tab=31)
    r = out["results"]
    store = out["sessionStore"]
    assert store[_COMMITTED_KEY] == {"runId": "run-a", "tabId": 30}
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
    assert "openadapt_copilot_revoked_run" not in store
    assert r[8]["activeRunTabId"] is None and r[9]["activeRunTabId"] is None
    tab, messages = _restarted_run_tab(store, tabs=[_RUN_TAB])
    assert tab is None
    assert not any(
        m["tabId"] == 30 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in messages
    )


def test_closing_the_old_tab_while_the_commit_waits_behind_another_write() -> None:
    # Run A on tab 30 is rebound to 31. While the proposal is being written,
    # tab 30 opens a popup, whose write queues ahead of the commit. Tab 30
    # closes while the popup's write is in flight: the commit has not
    # started, so A is revoked at once and the commit is never written.
    popup = {
        "id": 41,
        "windowId": 3,
        "active": True,
        "openerTabId": 30,
        "url": "https://sso.example.com/login",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 80},
                _begin_poll("p1", tabId=31),
                {"op": "waitStorageSet"},
                {"op": "open", "tab": popup, "wait": False},
                # The proposal lands; the popup's write is in flight, and the
                # commit waits behind it.
                {"op": "sleep", "ms": 100},
                {"op": "close", "tabId": 30},
                {"op": "await", "id": "p1"},
                {"op": "sleep", "ms": 300},
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    assert any(
        s["values"].get(_COMMITTED_KEY) == {"runId": "run-a", "tabId": 30}
        and s["values"][_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
        for s in out["sessionSets"]
    )
    # The commit (31 in force) is never written.
    assert not any(
        s["values"].get(_BOUND_KEY) == {"runId": "run-a", "tabId": 31}
        and s["values"].get(_COMMITTED_KEY) is None
        for s in out["sessionSets"]
    )
    assert store["openadapt_copilot_revoked_run"] == "run-a"
    assert r[6]["activeRunTabId"] is None and r[7]["activeRunTabId"] is None
    assert not any(
        m["tabId"] == 31 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    tab, messages = _restarted_run_tab(store)
    assert tab is None
    assert not any(
        m["tabId"] == 31 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in messages
    )


def test_a_superseded_first_bind_never_sends_final_captions_after_a_restart() -> None:
    # Run A starts unbound. Its first bind, to tab 30, is slow to write; a
    # newer poll meanwhile reports A finished, so A never takes tab 30. The
    # bind's write lands and the write correcting it fails. A restarted
    # worker polling the finished run sends tab 30 no captions either.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(),
                {"op": "storageSetDelay", "ms": 80},
                _begin_poll("p1", tabId=30),
                {"op": "waitStorageSet"},
                {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]},
                {"op": "host", "state": _captions("run-a", "verified_done", 1)},
                _sync(windowId=1),
                {"op": "await", "id": "p1"},
                {"op": "sleep", "ms": 200},
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    assert r[0]["activeRunTabId"] is None
    assert all(step["activeRunTabId"] is None for step in r)
    assert not any(30 in step["highlightedTabs"] for step in r)
    assert _final_caption_tabs(store, "run-a") == []
    # Storage holds the bind as proposed, beside the binding in force: A with
    # no tab yet.
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    assert store[_COMMITTED_KEY] == {"runId": "run-a", "tabId": None}


def test_a_restart_drops_a_popup_whose_opener_closed() -> None:
    # Run tab 30, while recording, opens popup 41, which opens popup 42.
    # Closing 41 takes both out of scope, but the write fails, so storage
    # still holds both. The worker restarts with tabs 30 and 42 open: 42,
    # whose opener is gone, never comes back into run scope.
    popup = {
        "id": 41,
        "windowId": 3,
        "active": True,
        "openerTabId": 30,
        "url": "https://sso.example.com/login",
    }
    child = {
        "id": 42,
        "windowId": 4,
        "active": True,
        "openerTabId": 41,
        "url": "https://sso.example.com/mfa",
    }
    recorded = {
        "id": 50,
        "windowId": 2,
        "active": True,
        "url": "https://mail.example.org/",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                _start(window_id=1),
                {"op": "open", "tab": popup},
                {"op": "open", "tab": child},
                {"op": "storageSetRejects", "rejects": [{"key": _POPUPS_KEY}]},
                {"op": "close", "tabId": 41},
            ],
        }
    )
    r = out["results"]
    assert r[3]["popups"] == [41, 42]
    assert r[5]["popups"] == []
    store = out["sessionStore"]
    assert [p["childTabId"] for p in store[_POPUPS_KEY]] == [41, 42]
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [_RUN_TAB, {**child, "active": False}, recorded],
            "steps": [
                _start(window_id=2),
                _sync(windowId=1),
                _caption_ready(42),
                {"op": "evidence", "tabId": 42},
            ],
        }
    )
    r = out["results"]
    assert r[0]["recordingTabId"] == 50
    assert r[1]["activeRunTabId"] == 30
    assert 30 in r[1]["highlightedTabs"]
    assert all(42 not in step["highlightedTabs"] for step in r)
    assert all(42 not in step["popups"] for step in r)
    assert r[3]["captured"] is False
    assert not any(
        m["tabId"] == 42 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    assert out["sessionStore"][_POPUPS_KEY] == []


def test_a_restart_drops_a_popup_that_loaded_a_browser_page() -> None:
    # Run tab 30, while recording, opens popup 41, which opens popup 42. 41 loads the new tab
    # page, which takes both out of scope, but the write fails, so storage
    # still holds both. The worker restarts with all three tabs open and 41
    # still on the new tab page: neither popup comes back into run scope.
    popup = {
        "id": 41,
        "windowId": 3,
        "active": True,
        "openerTabId": 30,
        "url": "https://sso.example.com/login",
    }
    child = {
        "id": 42,
        "windowId": 4,
        "active": True,
        "openerTabId": 41,
        "url": "https://sso.example.com/mfa",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                _start(window_id=1),
                {"op": "open", "tab": popup},
                {"op": "open", "tab": child},
                {"op": "storageSetRejects", "rejects": [{"key": _POPUPS_KEY}]},
                {"op": "update", "tabId": 41, "change": {"url": "chrome://newtab/"}},
            ],
        }
    )
    r = out["results"]
    assert r[3]["popups"] == [41, 42]
    assert r[5]["popups"] == []
    store = out["sessionStore"]
    assert [p["childTabId"] for p in store[_POPUPS_KEY]] == [41, 42]
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [
                _RUN_TAB,
                {**popup, "active": False, "url": "chrome://newtab/"},
                {**child, "active": False},
            ],
            "steps": [
                _sync(windowId=1),
                _caption_ready(42),
                {"op": "evidence", "tabId": 42},
            ],
        }
    )
    r = out["results"]
    assert r[0]["activeRunTabId"] == 30
    assert 30 in r[0]["highlightedTabs"]
    for tab_id in (41, 42):
        assert all(tab_id not in step["highlightedTabs"] for step in r)
        assert all(tab_id not in step["popups"] for step in r)
        assert not any(
            m["tabId"] == tab_id and m["type"] == "SET_RUN_ACTIVE" and m["active"]
            for m in out["tabMessages"]
        )
    assert r[2]["captured"] is False
    assert out["sessionStore"][_POPUPS_KEY] == []


def test_a_restart_drops_a_popup_on_a_page_chrome_hides() -> None:
    # Run tab 30, while recording, opens popup 41, which opens popup 42. 41
    # loads a page Chrome names neither as url nor as pendingUrl (a browser
    # page, with host access to web pages only), which takes both out of
    # scope, but the write fails, so storage still holds both. The worker
    # restarts with all three tabs open and 41 still on that page: neither
    # popup comes back into run scope.
    popup = {
        "id": 41,
        "windowId": 3,
        "active": True,
        "openerTabId": 30,
        "url": "https://sso.example.com/login",
    }
    child = {
        "id": 42,
        "windowId": 4,
        "active": True,
        "openerTabId": 41,
        "url": "https://sso.example.com/mfa",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                _start(window_id=1),
                {"op": "open", "tab": popup},
                {"op": "open", "tab": child},
                {"op": "storageSetRejects", "rejects": [{"key": _POPUPS_KEY}]},
                _update(41, hidden=True, status="loading"),
            ],
        }
    )
    r = out["results"]
    assert r[3]["popups"] == [41, 42]
    assert r[5]["popups"] == []
    store = out["sessionStore"]
    assert [p["childTabId"] for p in store[_POPUPS_KEY]] == [41, 42]
    hidden = {k: v for k, v in popup.items() if k != "url"}
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [_RUN_TAB, {**hidden, "active": False}, {**child, "active": False}],
            "steps": [
                _sync(windowId=1),
                _caption_ready(42),
                {"op": "evidence", "tabId": 42},
            ],
        }
    )
    r = out["results"]
    assert r[0]["activeRunTabId"] == 30
    assert 30 in r[0]["highlightedTabs"]
    for tab_id in (41, 42):
        assert all(tab_id not in step["highlightedTabs"] for step in r)
        assert all(tab_id not in step["popups"] for step in r)
        assert not any(
            m["tabId"] == tab_id and m["type"] == "SET_RUN_ACTIVE" and m["active"]
            for m in out["tabMessages"]
        )
    assert r[2]["captured"] is False
    assert out["sessionStore"][_POPUPS_KEY] == []


_SSO_POPUP = {
    "id": 41,
    "windowId": 3,
    "active": True,
    "openerTabId": 30,
    "url": "https://sso.example.com/login",
}
_SSO_CHILD = {
    "id": 42,
    "windowId": 4,
    "active": True,
    "openerTabId": 41,
    "url": "https://sso.example.com/mfa",
}


def _evicted_popups_store(steps_after: list[dict], **scenario: object) -> dict:
    # Run tab 30, while recording, opens popup 41, which opens popup 42. 41
    # loads a page Chrome hides, which takes both out of scope, but that
    # write fails; `steps_after` follow.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                _start(window_id=1),
                {"op": "open", "tab": _SSO_POPUP},
                {"op": "open", "tab": _SSO_CHILD},
                {"op": "storageSetRejects", "rejects": [{"key": _POPUPS_KEY}]},
                _update(41, hidden=True, status="loading"),
                *steps_after,
            ],
            **scenario,
        }
    )
    r = out["results"]
    assert r[3]["popups"] == [41, 42]
    assert r[5]["popups"] == []
    return out


def _assert_restart_keeps_evicted_popups_out(store: dict) -> None:
    # A worker restarted with 41 back on a web page polls the same run:
    # neither popup comes back into run scope.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [
                _RUN_TAB,
                {**_SSO_POPUP, "active": False, "url": "https://other.example/"},
                {**_SSO_CHILD, "active": False},
            ],
            "steps": [
                _sync(windowId=1),
                _caption_ready(41),
                _caption_ready(42),
                {"op": "evidence", "tabId": 41},
                {"op": "evidence", "tabId": 42},
            ],
        }
    )
    r = out["results"]
    assert r[0]["activeRunTabId"] == 30
    assert 30 in r[0]["highlightedTabs"]
    for tab_id in (41, 42):
        assert all(tab_id not in step["highlightedTabs"] for step in r)
        assert all(tab_id not in step["popups"] for step in r)
        assert not any(
            m["tabId"] == tab_id and m["type"] == "SET_RUN_ACTIVE" and m["active"]
            for m in out["tabMessages"]
        )
    assert r[3]["captured"] is False
    assert r[4]["captured"] is False


def test_a_failed_popup_cleanup_is_written_again_on_the_next_tab_event() -> None:
    # The cleanup write fails; storage takes writes again, and 41 then loads
    # an unrelated web page. That event writes the cleanup again, so a
    # restarted worker restores neither popup, though 41 is on a web page.
    out = _evicted_popups_store(
        [
            {"op": "storageSetRejects", "rejects": []},
            _update(41, url="https://other.example/", status="loading"),
        ]
    )
    assert out["results"][7]["popups"] == []
    store = out["sessionStore"]
    assert store[_POPUPS_KEY] == []
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    _assert_restart_keeps_evicted_popups_out(store)


def test_a_failed_popup_cleanup_removes_the_stored_popups() -> None:
    # The cleanup write fails and every later write including the popups
    # fails too, but storage can still remove them: the stored popups are
    # removed, so a restarted worker restores neither popup, even with no
    # later event before it restarts.
    out = _evicted_popups_store([], storageRemove=True)
    store = out["sessionStore"]
    assert _POPUPS_KEY not in store
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    _assert_restart_keeps_evicted_popups_out(store)


def test_a_failed_popup_cleanup_is_retried_after_events_during_its_remove() -> None:
    # Run A on tab 30 opened popup 41, and both are stored. 41 loads a page
    # Chrome hides; that cleanup write fails, and removing the stored popups
    # instead is slow and fails too. While that removal is pending, storage
    # takes writes again, 41 loads an unrelated web page, and its page
    # reports in. Neither event finds a failed write to retry yet; once the
    # removal fails, the cleanup is written once more, so a restarted worker
    # restores no popup 41, though it is on a web page.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "storageRemove": True,
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                _start(window_id=1),
                {"op": "open", "tab": _SSO_POPUP},
                {"op": "storageSetRejects", "rejects": [{"key": _POPUPS_KEY}]},
                {"op": "storageRemove", "ms": 80, "fails": True},
                _update(41, hidden=True, status="loading"),
                {"op": "storageSetRejects", "rejects": []},
                _update(41, url="https://other.example/", status="loading"),
                _caption_ready(41),
                {"op": "sleep", "ms": 300},
            ],
        }
    )
    r = out["results"]
    assert r[2]["popups"] == [41]
    assert r[5]["popups"] == []
    store = out["sessionStore"]
    assert store[_POPUPS_KEY] == []
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    _assert_restart_keeps_evicted_popups_out(store)


def test_a_failed_popup_cleanup_is_retried_after_a_poll_during_its_remove() -> None:
    # Run A on tab 30 opened popup 41, and both are stored. A poll fails,
    # which lets 41 go; that cleanup write fails, and removing the stored
    # popups instead is slow and fails too. While that removal is pending,
    # storage takes writes again and a poll succeeds: it finds no failed
    # write to retry yet. Once the removal fails, the cleanup is written once
    # more, so a restarted worker restores no popup 41.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "storageRemove": True,
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "open", "tab": _SSO_POPUP},
                {"op": "storageSetRejects", "rejects": [{"key": _POPUPS_KEY}]},
                {"op": "storageRemove", "ms": 150, "fails": True},
                {"op": "hostFails", "fails": True},
                _sync(tabId=30),
                {"op": "hostFails", "fails": False},
                {"op": "storageSetRejects", "rejects": []},
                _sync(tabId=30),
                {"op": "sleep", "ms": 400},
            ],
        }
    )
    r = out["results"]
    assert r[1]["popups"] == [41]
    assert r[5]["popups"] == []
    store = out["sessionStore"]
    assert store[_POPUPS_KEY] == []
    _assert_restart_keeps_evicted_popups_out(store)


def test_a_popup_evicted_while_the_startup_read_fails_stays_dropped() -> None:
    # Run A on tab 30 opened popup 41, and both are stored. A restarted
    # worker's first reads fail; meanwhile 41 goes to a page Chrome hides,
    # then to an unrelated web page, and reports in. That event reads the
    # stored state again and writes the cleanup, so a second restart
    # restores no popup 41, though it is on a web page.
    first = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                _start(window_id=1),
                {"op": "open", "tab": _SSO_POPUP},
            ],
        }
    )
    stored = first["sessionStore"]
    assert [p["childTabId"] for p in stored[_POPUPS_KEY]] == [41]
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "sessionStore": stored,
            # The startup read (which the first update waits on) and the read
            # the second update retries fail; the page reporting in reads it.
            "storageGetFailures": 2,
            "tabs": [_RUN_TAB, {**_SSO_POPUP, "active": False}],
            "steps": [
                _update(41, hidden=True, status="loading"),
                _update(41, url="https://other.example/", status="loading"),
                _caption_ready(41),
                {"op": "sleep", "ms": 60},
            ],
        }
    )
    store = out["sessionStore"]
    assert store[_POPUPS_KEY] == []
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    _assert_restart_keeps_evicted_popups_out(store)


def test_a_popup_evicted_while_a_slow_startup_read_fails_stays_dropped() -> None:
    # Run A on tab 30 opened popup 41, and both are stored. A restarted
    # worker's startup read fails, but only after 100ms; meanwhile 41 goes to
    # a page Chrome hides, then to an unrelated web page, and reports in. All
    # three events find that read in flight, so once it fails the state is
    # read once more and the cleanup written: a second restart restores no
    # popup 41.
    first = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                _start(window_id=1),
                {"op": "open", "tab": _SSO_POPUP},
            ],
        }
    )
    stored = first["sessionStore"]
    assert [p["childTabId"] for p in stored[_POPUPS_KEY]] == [41]
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "sessionStore": stored,
            "storageGetFailures": 1,
            "storageGetFailureDelayMs": 100,
            "tabs": [_RUN_TAB, {**_SSO_POPUP, "active": False}],
            "steps": [
                _update(41, hidden=True, status="loading"),
                _update(41, url="https://other.example/", status="loading"),
                _caption_ready(41),
                {"op": "sleep", "ms": 300},
            ],
        }
    )
    store = out["sessionStore"]
    assert store[_POPUPS_KEY] == []
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    _assert_restart_keeps_evicted_popups_out(store)


def test_popups_are_still_stored_and_restored_while_writes_succeed() -> None:
    # No write fails: both popups are stored, and a restarted worker restores
    # them for the run on tab 30 (back in run scope; no recording survives a
    # restart).
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "storageRemove": True,
            "tabs": [_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                _start(window_id=1),
                {"op": "open", "tab": _SSO_POPUP},
                {"op": "open", "tab": _SSO_CHILD},
                _update(41, url="https://sso.example.com/next", status="loading"),
            ],
        }
    )
    assert out["results"][4]["popups"] == [41, 42]
    store = out["sessionStore"]
    assert [p["childTabId"] for p in store[_POPUPS_KEY]] == [41, 42]
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "sessionStore": store,
            "storageGetDelayMs": 40,
            "tabs": [
                _RUN_TAB,
                {**_SSO_POPUP, "active": False},
                {**_SSO_CHILD, "active": False},
            ],
            "steps": [_sync(windowId=1)],
        }
    )
    r = out["results"]
    assert r[0]["activeRunTabId"] == 30
    assert r[0]["popups"] == [41, 42]
    for tab_id in (41, 42):
        assert any(
            m["tabId"] == tab_id and m["type"] == "SET_RUN_ACTIVE" and m["active"]
            for m in out["tabMessages"]
        )


def _rebind_closing_the_proposed_tab(proposal_fails: bool) -> dict:
    # Run A on tab 30 is rebound to 31, and 31 closes while the proposal (31
    # proposed, 30 in force) is being written. The proposal lands or fails as
    # asked; every write after it fails.
    rejects = {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]}
    steps = [_sync(tabId=30), {"op": "storageSetDelay", "ms": 80}]
    if proposal_fails:
        steps.append(rejects)
    steps += [
        _begin_poll("p1", tabId=31),
        {"op": "waitStorageSet"},
        {"op": "close", "tabId": 31},
        rejects,
        {"op": "await", "id": "p1"},
        {"op": "sleep", "ms": 300},
    ]
    return _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": steps,
        }
    )


def test_closing_the_proposed_tab_before_a_failed_proposal_keeps_the_run() -> None:
    # The proposal fails: storage never named 31 and still holds A on 30. The
    # live worker keeps A on 30, as a restarted worker with 30 open does.
    out = _rebind_closing_the_proposed_tab(proposal_fails=True)
    r = out["results"]
    store = out["sessionStore"]
    assert not any(
        (s["values"].get(_BOUND_KEY) or {}).get("tabId") == 31
        for s in out["sessionSets"]
    )
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    assert "openadapt_copilot_revoked_run" not in store
    assert r[-1]["activeRunTabId"] == 30
    tab, _ = _restarted_run_tab(store, tabs=[_RUN_TAB])
    assert tab == 30


def test_closing_the_proposed_tab_before_a_stored_proposal_revokes_the_run() -> None:
    # The proposal lands after 31 closed, and the revocation fails: storage
    # names 31, closed, as proposed. The live worker revokes A once the
    # proposal is stored, as a restarted worker with 30 open does.
    out = _rebind_closing_the_proposed_tab(proposal_fails=False)
    r = out["results"]
    store = out["sessionStore"]
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
    assert store[_COMMITTED_KEY] == {"runId": "run-a", "tabId": 30}
    assert "openadapt_copilot_revoked_run" not in store
    assert r[-1]["activeRunTabId"] is None
    assert not any(
        m["tabId"] == 31 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in out["tabMessages"]
    )
    tab, messages = _restarted_run_tab(store, tabs=[_RUN_TAB])
    assert tab is None
    assert not any(
        m["tabId"] == 30 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in messages
    )


def test_a_superseded_proposal_stored_after_its_tab_closed_revokes_the_run() -> None:
    # Run A on tab 30: poll 1's rebind to 31 is slow to write. Poll 2 keeps A
    # on 30, which supersedes it, and 31 closes. Poll 1's proposal (31
    # proposed, 30 in force) then lands, and every later write fails, so
    # storage names closed 31 as proposed. The live worker revokes A, as a
    # restarted worker with 30 open does.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 80},
                _begin_poll("p1", tabId=31),
                {"op": "waitStorageSet"},
                _begin_poll("p2", tabId=30),
                {"op": "await", "id": "p2"},
                {"op": "close", "tabId": 31},
                {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]},
                {"op": "await", "id": "p1"},
                {"op": "sleep", "ms": 300},
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    assert r[5]["activeRunTabId"] == 30
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
    assert store[_COMMITTED_KEY] == {"runId": "run-a", "tabId": 30}
    assert r[-1]["activeRunTabId"] is None
    tab, messages = _restarted_run_tab(store, tabs=[_RUN_TAB])
    assert tab is None
    assert not any(
        m["tabId"] == 30 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in messages
    )


def test_closing_a_tab_whose_stale_proposal_is_still_stored_revokes_the_run() -> None:
    # Run A on tab 30 is rebound to 31: the proposal (31 proposed, 30 in
    # force) lands, then the commit and the write correcting it fail, so A
    # stays on 30 while storage still names 31 as proposed. A later rebind
    # to 31 fails too, and 31 closes: the live worker revokes A, as a
    # restarted worker with 30 open does.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 40},
                _begin_poll("p1", tabId=31),
                {"op": "waitStorageSet"},
                {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]},
                {"op": "await", "id": "p1"},
                {"op": "sleep", "ms": 200},
                _begin_poll("p2", tabId=31),
                {"op": "waitStorageSet"},
                {"op": "close", "tabId": 31},
                {"op": "await", "id": "p2"},
                {"op": "sleep", "ms": 200},
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    assert r[6]["activeRunTabId"] == 30
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
    assert store[_COMMITTED_KEY] == {"runId": "run-a", "tabId": 30}
    assert r[-1]["activeRunTabId"] is None
    tab, messages = _restarted_run_tab(store, tabs=[_RUN_TAB])
    assert tab is None
    assert not any(
        m["tabId"] == 30 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in messages
    )


def _close_proposed_tab_during_correction(*, correction_fails: bool) -> dict:
    # Run A on tab 30: poll 1's rebind to 31 is slow to write. Poll 2 keeps A
    # on 30, which supersedes it. Poll 1's proposal (31 proposed, 30 in force)
    # lands, and the write correcting it (30 in force, nothing proposed)
    # starts. While that write is in flight, 31 closes and every later write
    # of the bound run fails.
    rejects = [{"key": _BOUND_KEY, "tabId": 30}] if correction_fails else []
    return _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 80},
                _begin_poll("p1", tabId=31),
                {"op": "waitStorageSet"},
                _begin_poll("p2", tabId=30),
                {"op": "await", "id": "p2"},
                {"op": "storageSetRejects", "rejects": rejects},
                {"op": "await", "id": "p1"},
                {"op": "sleep", "ms": 20},
                {"op": "close", "tabId": 31},
                {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]},
                {"op": "sleep", "ms": 300},
            ],
        }
    )


def test_closing_the_proposed_tab_during_a_stored_correction_keeps_the_run() -> None:
    # The correction is stored: storage no longer names closed 31, so a
    # restarted worker keeps A on 30, and so does the live worker.
    out = _close_proposed_tab_during_correction(correction_fails=False)
    r = out["results"]
    store = out["sessionStore"]
    assert r[9]["activeRunTabId"] == 30
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 30}
    assert store.get(_COMMITTED_KEY) is None
    assert r[-1]["activeRunTabId"] == 30
    tab, _ = _restarted_run_tab(store, tabs=[_RUN_TAB])
    assert tab == 30


def test_closing_the_proposed_tab_during_a_failed_correction_revokes_the_run() -> None:
    # The correction fails too: storage still names closed 31 as proposed, so
    # a restarted worker revokes A, and so does the live worker.
    out = _close_proposed_tab_during_correction(correction_fails=True)
    r = out["results"]
    store = out["sessionStore"]
    # The live worker waits for the correction before it revokes A.
    assert r[9]["activeRunTabId"] == 30
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
    assert store[_COMMITTED_KEY] == {"runId": "run-a", "tabId": 30}
    assert r[-1]["activeRunTabId"] is None
    tab, messages = _restarted_run_tab(store, tabs=[_RUN_TAB])
    assert tab is None
    assert not any(
        m["tabId"] == 30 and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in messages
    )


def test_closing_the_proposed_tab_during_a_stored_run_change_keeps_the_run() -> None:
    # Run A on tab 30: poll 1's rebind to 31 is slow to write, poll 2 keeps A
    # on 30, and the write correcting poll 1's proposal fails, so storage
    # names 31 as proposed, 30 in force. Run B then starts: its first write
    # (B with no tab, A on 30 in force) overwrites that proposal, and 31
    # closes while it is in flight. It is stored, and every later write of
    # the bound run fails. Storage no longer names 31, so a restarted worker
    # keeps A on 30, and so does the live worker.
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 80},
                _begin_poll("p1", tabId=31),
                {"op": "waitStorageSet"},
                _begin_poll("p2", tabId=30),
                {"op": "await", "id": "p2"},
                {
                    "op": "storageSetRejects",
                    "rejects": [{"key": _BOUND_KEY, "tabId": 30}],
                },
                {"op": "await", "id": "p1"},
                {"op": "sleep", "ms": 200},
                {"op": "host", "state": _captions("run-b", None, 1)},
                # The poll first writes the correction again twice, which
                # fails, and then B's first write: 31 closes while that is in
                # flight.
                {"op": "storageSetDelay", "ms": 150},
                _begin_poll("p3", tabId=30),
                {"op": "waitStorageSet", "count": 3},
                {"op": "close", "tabId": 31},
                {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]},
                {"op": "await", "id": "p3"},
                {"op": "sleep", "ms": 600},
                # The host reports A again: the live worker still has A on 30.
                {"op": "storageSetDelay", "ms": 0},
                {"op": "host", "state": _captions("run-a", None, 1)},
                _sync(windowId=1),
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    assert any(
        s["values"][_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
        and s["values"].get(_COMMITTED_KEY) == {"runId": "run-a", "tabId": 30}
        for s in out["sessionSets"]
    )
    assert store[_BOUND_KEY] == {"runId": "run-b", "tabId": None}
    assert store[_COMMITTED_KEY] == {"runId": "run-a", "tabId": 30}
    assert "openadapt_copilot_revoked_run" not in store
    assert r[-1]["activeRunTabId"] == 30
    tab, _ = _restarted_run_tab(store, tabs=[_RUN_TAB])
    assert tab == 30


def test_a_popup_write_during_a_rebind_keeps_the_proposal_for_a_restart() -> None:
    # Run A on tab 30 is rebound to 31. While the proposal (31 proposed, 30
    # in force) is being written, tab 30 opens a popup, whose write queues
    # ahead of the commit. Tab 31 closes while the popup's write is in
    # flight, and every later write fails: the live worker revokes A, and
    # the popup's write still stores the proposal beside 30, so a worker
    # restarted with 30 open revokes A too, never reviving it on 30.
    popup = {
        "id": 41,
        "windowId": 3,
        "active": True,
        "openerTabId": 30,
        "url": "https://sso.example.com/login",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                {"op": "storageSetDelay", "ms": 80},
                _begin_poll("p1", tabId=31),
                {"op": "waitStorageSet"},
                {"op": "open", "tab": popup, "wait": False},
                # The proposal lands; the popup's write is in flight, and the
                # commit waits behind it.
                {"op": "sleep", "ms": 100},
                {"op": "close", "tabId": 31},
                {"op": "storageSetRejects", "rejects": [{"key": _BOUND_KEY}]},
                {"op": "await", "id": "p1"},
                {"op": "sleep", "ms": 300},
            ],
        }
    )
    r = out["results"]
    store = out["sessionStore"]
    popup_writes = [
        s["values"]
        for s in out["sessionSets"]
        if any(p["childTabId"] == 41 for p in s["values"].get(_POPUPS_KEY) or [])
    ]
    assert popup_writes
    assert all(
        v[_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
        and v[_COMMITTED_KEY] == {"runId": "run-a", "tabId": 30}
        for v in popup_writes
    )
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
    assert store[_COMMITTED_KEY] == {"runId": "run-a", "tabId": 30}
    assert r[7]["activeRunTabId"] is None and r[8]["activeRunTabId"] is None
    tab, messages = _restarted_run_tab(
        store, tabs=[_RUN_TAB, {**popup, "active": False}]
    )
    assert tab is None
    assert not any(
        m["tabId"] in (30, 41) and m["type"] == "SET_RUN_ACTIVE" and m["active"]
        for m in messages
    )


def test_a_popup_write_after_a_rebind_commits_stores_only_the_new_tab() -> None:
    # Once the rebind to 31 is committed, a popup's write stores 31 as the
    # binding in force, with no proposal beside it.
    popup = {
        "id": 41,
        "windowId": 3,
        "active": True,
        "openerTabId": 31,
        "url": "https://sso.example.com/login",
    }
    out = _run(
        {
            "lastFocusedWindowId": 1,
            "hostState": _captions("run-a", None, 1),
            "tabs": [_RUN_TAB, _OTHER_RUN_TAB],
            "steps": [
                _sync(tabId=30),
                _sync(tabId=31),
                {"op": "open", "tab": popup},
            ],
        }
    )
    r = out["results"]
    assert r[1]["activeRunTabId"] == 31 and r[2]["popups"] == [41]
    store = out["sessionStore"]
    assert store[_BOUND_KEY] == {"runId": "run-a", "tabId": 31}
    assert store[_COMMITTED_KEY] is None
    assert [p["childTabId"] for p in store[_POPUPS_KEY]] == [41]


CONTENT_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const [contentPath] = process.argv.slice(1);
let listener = null;
let readyState = 'complete';
const domReady = [];
const field = {
  attrs: {},
  setAttribute(k, v) { this.attrs[k] = String(v); },
  removeAttribute(k) { delete this.attrs[k]; },
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
};
const document = {
  get readyState() { return readyState; },
  addEventListener: (type, fn) => { if (type === 'DOMContentLoaded') domReady.push(fn); },
  removeEventListener: () => {},
  createElement: () => ({ setAttribute() {} }),
  head: { appendChild() {} },
  documentElement: {},
  querySelector: (sel) => (sel === '#field-0' ? field : null),
  querySelectorAll: (sel) =>
    sel === '[data-openadapt-copilot-state]' && 'data-openadapt-copilot-state' in field.attrs ? [field] : [],
};
const ctx = vm.createContext({
  chrome: { runtime: { onMessage: { addListener: (fn) => { listener = fn; } }, sendMessage: () => {} } },
  window: { addEventListener() {}, removeEventListener() {}, location: { href: 'https://sso.example.com/' } },
  document, location: { href: 'https://sso.example.com/' },
  MutationObserver: class { observe() {} disconnect() {} },
  URL, Date, Map, Set, setTimeout, clearTimeout,
});
ctx.window.top = ctx.window;
ctx.globalThis = ctx;
vm.runInContext(fs.readFileSync(contentPath, 'utf8'), ctx);
const apply = { type: 'COPILOT_APPLY_HIGHLIGHTS', highlights: [{ dom_selector: '#field-0', badge_state: 'halt', caption: 'Check' }] };
const out = {};
listener(apply, {}, () => {});
out.applied = field.getAttribute('data-openadapt-copilot-caption');
listener({ type: 'COPILOT_CLEAR_HIGHLIGHTS' }, {}, () => {});
out.cleared = field.getAttribute('data-openadapt-copilot-caption');
// A clear that arrives while the page loads also drops captions queued for
// DOMContentLoaded.
readyState = 'loading';
listener(apply, {}, () => {});
listener({ type: 'COPILOT_CLEAR_HIGHLIGHTS' }, {}, () => {});
readyState = 'complete';
domReady.forEach((fn) => fn());
out.afterLoad = field.getAttribute('data-openadapt-copilot-caption');
console.log(JSON.stringify(out));
"""


def test_content_clears_a_rendered_caption_on_request() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    proc = subprocess.run(
        [node, "-e", CONTENT_HARNESS, str(EXT_DIR / "content.js")],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out == {"applied": "Check", "cleared": None, "afterLoad": None}
