// OpenAdapt optional extension evidence (service worker).
// Relays content-script evidence to the local native host only while recording,
// and only from the recording's tab, the run tab and the popups they open.
// Shows a visible REC badge. No remote endpoints.
'use strict';

// Network-save redaction (Part of #1872). Without it, no network evidence is
// captured at all: the listeners below fail closed.
if (typeof importScripts === 'function') {
  try {
    importScripts('network_redact.js');
  } catch (e) {}
}

const NATIVE_HOST = 'com.openadapt.extension';
const SCHEMA = 'openadapt.extension-evidence/1';

let recording = false;
let port = null;
let queued = [];
let copilotPort = null;
let copilotPending = new Map(); // requestId -> { resolve, timer, expectedType }
let nextCopilotRequestId = 1;
let copilotHaltCount = 0;
let lastCopilotHighlights = [];
// The run whose state lastCopilotHighlights came from. Cached highlights go
// only to that run's tabs.
let lastCopilotHighlightsRunId = null;
let copilotRunActive = false;
let activeRunTabId = null;
// The tab the latest run used. After the run ends, its final highlights (for
// example the green "filled" badges) stay on this tab until another run starts
// or the tab closes; no other tab receives them.
let lastRunTabId = null;
// The run the side panel last synced, and the run lastRunTabId was bound for.
// A finished run's captions go only to the tab bound for that same run.
let copilotRunId = null;
let lastRunId = null;
// Whether the host reported lastRunId finished (a terminal outcome) while it
// was bound to lastRunTabId. Only then does that tab keep its final captions:
// a failed poll ends nothing, so its live captions are never replayed as final.
let lastRunConfirmedTerminal = false;
// The run ID the run tab was bound for, and a run whose tab closed. A closed
// run tab is never replaced: that run stays unbound until a new run ID starts,
// so the next side-panel poll cannot hand it whatever tab Chrome activated.
// boundRunTabId is the tab bound for boundRunId. It outlives activeRunTabId
// (cleared while host sync fails or after a worker restart), so closing that
// tab still revokes the run, and the run only ever rebinds to that tab.
let boundRunId = null;
let boundRunTabId = null;
let revokedRunId = null;
// The revoked run whose revocation is known to be in session storage. Until it
// matches revokedRunId, every poll for that run retries the write, so a worker
// restarted later never reads the run back as bound but not revoked.
let persistedRevokedRunId = null;
// Bindings whose write is still in flight. A tab closed during the write
// revokes its run at once, so the write landing later never activates it.
const pendingBinds = new Set(); // { runId, tabId, closed, generation }
// Bumped each time a run change starts; a change superseded during its write
// leaves the bound run to the newer one, and a bind started before it never
// activates a tab or writes the binding once it lands.
let runChangeGeneration = 0;
// Bumped by every COPILOT_SYNC_STATE and every revocation. A poll that finds
// it changed after an await is superseded: it neither caches, confirms nor
// sends captions, so an older poll never overwrites a newer poll's result.
let copilotSyncSeq = 0;
// The newest poll that set or kept the run tab. A binding asked for by an
// older poll never lands over it. A newer poll that only waited for that
// binding (one already in flight for the run) leaves it free to land.
let runTabDecisionSeq = 0;
// Whether a poll has reported the host's run since this worker started. Until
// then, popups restored for the stored run wait for it (see
// isUnconfirmedRunPopup).
let runStatePolled = false;
// Bumped whenever the recording or the run tab changes. An async step that
// checked capture scope re-checks it against the same epochs after awaiting.
let recordingEpoch = 0;
let runEpoch = 0;
// The tab a side-panel recording started on. A recording captures only this
// tab, the active run tab and the popups they open: webmail or banking opened
// in another tab mid-recording must never reach extension_evidence.jsonl.
let recordingTabId = null;
// Identifies this worker's current recording. Popups that recording opens
// carry it; it is never restored from storage, so a popup restored after a
// worker restart never belongs to a recording started since.
const workerToken = Math.random().toString(36).slice(2);
let recordingSessionCount = 0;
let recordingToken = null;
// Ephemeral MV3 service worker state is mirrored into chrome.storage.session
// whenever available so popup tracking & per-tab auth pauses survive worker sleep.
// Each popup records its owners when it opens: openedByRun with runId (the run
// whose tab opened it) and recordingToken (the recording that opened it, in
// memory only).
let trackedPopups = new Map(); // childTabId -> { childTabId, childWindowId, parentTabId, parentWindowId, focused, openedAt, openedByRun, runId, recordingToken }
let authPauseByTab = new Map(); // tabId -> { paused: true, kind, tabId, origin, signals, detectedAt, hostAcked, mode }
// The bound run, the last-run tab, the popups and the revoked run are always
// written together, as one snapshot of this worker's state. True while that
// stored snapshot may differ from memory: a write failed, or one that was
// superseded landed last. Every poll, and every tab or runtime event after it
// (retryStaleSession), writes the whole snapshot again until one is stored, so
// a restarted worker never reads a binding to one tab and a last-run tab of
// another, a run's binding a newer run already replaced, or a popup this
// worker already let go.
let sessionPersistDirty = false;
// A retry of the whole snapshot (retryStaleSession) is queued: events that
// arrive meanwhile queue no other.
let sessionRetryQueued = false;
// An event needed the stored state read again while a read was already in
// flight (one it did not start, or one started before it): if that read
// fails, it is read once more, so the event's cleanup is still written.
let sessionHydrateRetryNeeded = false;
// Session writes issued and not yet settled (a failed write's fallback
// remove included).
let sessionWritesInFlight = 0;
// An event needed the whole snapshot written again while a write (or the
// retry itself) was in flight: if that write fails, the snapshot is written
// once more, so the event's cleanup is still stored.
let sessionWriteRetryNeeded = false;
// The popups storage may hold: those the last stored snapshot (or the state
// read at startup) named. A failed write that lets one of them go removes the
// stored popups instead, when it can (see persistSessionValues).
let storedPopupIds = new Set();
// The unresolved proposal storage holds, { runId, tabId }, or null: the tab a
// rebind of the stored run proposed, stored beside the binding in force (see
// storedProposedTabId). Set from the state read at startup and from every
// write of the bound run that is stored. While storage names a tab here, a
// restarted worker revokes the run if that tab is closed, so this worker
// revokes it too once it knows the tab closed (closeTabState, bindRunTab).
let storedProposedBinding = null;
// The write in flight that clears storedProposedBinding, storing the run on
// another tab, { runId, tabId, closedDuringClear }, or null. The proposed tab
// closing meanwhile defers to it (closeTabState): once it is stored, storage
// no longer names that tab, and the run stays on its tab, as a restarted
// worker would read it; if it fails, storage still names the closed tab, and
// the run is revoked here as a restarted worker would revoke it.
let clearingProposal = null;
// Every session write waits for the one before it to settle, so storage
// always ends with the last write issued: a slow write never lands over a
// newer one. A run state write builds its values when its turn comes, from
// the memory of that moment, and is dropped if it has nothing left to store
// (a proposal superseded while it waited).
let sessionWriteQueue = Promise.resolve();
// Settles once the run change or binding whose commit write is in flight has
// landed or failed. A poll waits for it before deciding the run tab.
let runCommitSettled = null;
// While hydration merges the stored state, writes wait for it to finish: a
// snapshot of half-restored memory would overwrite what is still being read.
let sessionHydrating = false;
let hydrationWriteWaiters = null;

const SESSION_POPUPS_KEY = 'openadapt_copilot_popups';
const SESSION_AUTH_KEY = 'openadapt_copilot_auth_pause';
const SESSION_REVOKED_RUN_KEY = 'openadapt_copilot_revoked_run';
const SESSION_BOUND_RUN_KEY = 'openadapt_copilot_bound_run';
const SESSION_LAST_RUN_KEY = 'openadapt_copilot_last_run';
// The binding still in force while the stored bound run is one memory has not
// taken yet (a run change away from a run's tab, or any binding of a run to a
// tab, written first; a run not yet on a tab is stored with no tab); null
// once the stored bound run is the one in force. A worker restarted after such
// a write was superseded, and its corrective write failed, restores this
// binding, never the one that was only proposed.
const SESSION_COMMITTED_RUN_KEY = 'openadapt_copilot_committed_run';
const VALID_AUTH_KINDS = new Set(['mfa', 'signin', 'sso']);
// Outcomes after which the run no longer drives the page (FormTxOutcome).
// Paused outcomes (halted_needs_human, auth_required, validation_blocked)
// keep the run, and its capture scope, alive.
const TERMINAL_RUN_OUTCOMES = new Set([
  'verified_done',
  'escalated_to_owner',
  'readback_refuted',
  'readback_incomplete',
  'delivery_uncertain',
  'aborted_by_human',
]);

function isActiveRunState(state) {
  return Boolean(
    state &&
      typeof state.run_id === 'string' &&
      state.run_id &&
      !TERMINAL_RUN_OUTCOMES.has(state.outcome)
  );
}

const EXPECTED_REPLY_TYPES = {
  COPILOT_GET_STATE: 'COPILOT_STATE',
  COPILOT_SUBMIT_DECISION: 'COPILOT_DECISION_ACK',
  COPILOT_AUTH_PAUSED: 'COPILOT_AUTH_PAUSED_ACK',
  COPILOT_AUTH_RESUMED: 'COPILOT_AUTH_RESUMED_ACK',
};

function hasActiveRun() {
  return Boolean(recording || copilotRunActive || Number.isInteger(activeRunTabId));
}

// Whether evidence from this tab may be captured: the recording's own tab, the
// Co-Pilot run tab, or a popup one of them opened. Every other tab is out of
// scope, whatever its content script sends.
function isCaptureTab(tabId) {
  if (!Number.isInteger(tabId)) return false;
  return isCaptureRoot(tabId) || isLivePopup(tabId);
}

// A capture root owns popups: the recording's tab while recording, and the
// Co-Pilot run tab.
function isCaptureRoot(tabId) {
  if (!Number.isInteger(tabId)) return false;
  return (
    (recording && tabId === recordingTabId) ||
    tabId === activeRunTabId
  );
}

// A tracked popup is live only while an owner it was opened for is live and
// the chain of openers above it reaches that owner's tab: the run it was
// opened for, on that run's tab, or the recording that opened it, on the
// recording's tab. When the recording stops, its tab closes, or the run ends
// or changes, the popups it opened lose capture at once, even if they stay
// open, and even if a new recording or run now uses the same opener tab.
function isLivePopup(tabId) {
  const entry = trackedPopups.get(tabId);
  if (!entry) return false;
  if (
    entry.openedByRun === true &&
    entry.runId === boundRunId &&
    popupReachesTab(tabId, activeRunTabId)
  ) {
    return true;
  }
  return Boolean(
    recording &&
      recordingToken &&
      entry.recordingToken === recordingToken &&
      popupReachesTab(tabId, recordingTabId)
  );
}

function popupReachesTab(tabId, rootTabId) {
  if (!Number.isInteger(rootTabId)) return false;
  let current = tabId;
  for (let depth = 0; depth < 16; depth += 1) {
    const entry = trackedPopups.get(current);
    if (!entry) return false;
    if (entry.parentTabId === rootTabId) return true;
    current = entry.parentTabId;
  }
  return false;
}

// Co-Pilot highlights belong to the run: they go only to the run tab and the
// popups opened for that run, never to the recording's tab or any other page.
// Once the run ends, only the tab it ran on keeps receiving its final
// highlights.
function isRunTab(tabId) {
  if (!Number.isInteger(tabId)) return false;
  // A live run with no bound tab shows its captions nowhere. A finished run
  // shows its final captions only on its own tab, once the host confirmed it
  // finished.
  if (!Number.isInteger(activeRunTabId)) {
    return !copilotRunActive && lastRunConfirmedTerminal && tabId === lastRunTabId;
  }
  if (tabId === activeRunTabId) return true;
  const entry = trackedPopups.get(tabId);
  return Boolean(
    entry &&
      entry.openedByRun === true &&
      entry.runId === boundRunId &&
      popupReachesTab(tabId, activeRunTabId)
  );
}

// The cached highlights this tab may show: the current run's, on its tabs.
function highlightsForTab(tabId) {
  if (!isRunTab(tabId) || !lastCopilotHighlightsRunId) return [];
  const ownerRunId = Number.isInteger(activeRunTabId) ? boundRunId : lastRunId;
  return lastCopilotHighlightsRunId === ownerRunId && lastCopilotHighlightsRunId === copilotRunId
    ? lastCopilotHighlights
    : [];
}

// The finished run's tab and whether the host confirmed it finished, stored
// so a restarted worker keeps its final captions on that tab.
function setLastRun(runId, tabId, confirmedTerminal) {
  const nextRunId = typeof runId === 'string' && runId ? runId : null;
  const nextTabId = Number.isInteger(tabId) ? tabId : null;
  const nextConfirmed = Boolean(confirmedTerminal && nextRunId && Number.isInteger(nextTabId));
  if (
    nextRunId === lastRunId &&
    nextTabId === lastRunTabId &&
    nextConfirmed === lastRunConfirmedTerminal
  ) {
    return;
  }
  lastRunId = nextRunId;
  lastRunTabId = nextTabId;
  lastRunConfirmedTerminal = nextConfirmed;
  void persistRunSnapshot();
}

function serializeLastRun() {
  return lastRunId && Number.isInteger(lastRunTabId)
    ? { runId: lastRunId, tabId: lastRunTabId, confirmedTerminal: lastRunConfirmedTerminal }
    : null;
}

// The whole run state as stored: the bound run, the last-run tab, the popups
// and, once a run was revoked, the revoked run. While a binding's proposal
// may be in storage and still can land (see bindRunTab), every write stores
// it as that proposal did, beside the binding in force: a write that lands
// after the proposed tab closed and the revocation failed to store then still
// lets a restarted worker revoke the run, as this one did.
function runSessionSnapshot() {
  const proposal = unresolvedProposal();
  const values = {
    [SESSION_BOUND_RUN_KEY]: proposal
      ? { runId: proposal.runId, tabId: proposal.tabId }
      : boundRunId
        ? { runId: boundRunId, tabId: boundRunTabId }
        : null,
    [SESSION_LAST_RUN_KEY]: proposal
      ? { runId: proposal.runId, tabId: proposal.tabId, confirmedTerminal: false }
      : serializeLastRun(),
    [SESSION_POPUPS_KEY]: serializePopups(),
    [SESSION_COMMITTED_RUN_KEY]: proposal ? { runId: boundRunId, tabId: boundRunTabId } : null,
  };
  if (revokedRunId) values[SESSION_REVOKED_RUN_KEY] = revokedRunId;
  return values;
}

// The binding whose proposal was written (or is being written) and which can
// still land: not yet committed, cancelled, closed or revoked. Null when none.
function unresolvedProposal() {
  for (const pending of pendingBinds) {
    if (
      pending.proposed &&
      !pending.closed &&
      pending.runId === boundRunId &&
      pending.runId !== revokedRunId &&
      pending.tabId !== boundRunTabId &&
      pendingBindCanLand(pending)
    ) {
      return pending;
    }
  }
  return null;
}

// The binding in force, stored with a run change written before memory takes
// it, when that write replaces a run's tab (bindRunTab stores its own). Writes that replace
// no tab store none: a restarted worker treats their bound run as it always
// has.
function committedRunOverride() {
  return boundRunId && Number.isInteger(boundRunTabId)
    ? { [SESSION_COMMITTED_RUN_KEY]: { runId: boundRunId, tabId: boundRunTabId } }
    : {};
}

// Write the current run state. `override` replaces some of its values: a
// binding or run change is written before memory takes it, and its caller
// writes the snapshot again if it is then not taken. A function `override`
// is called when the write's turn comes; returning null drops the write.
function persistRunSnapshot(override) {
  if (sessionHydrating) {
    // Written once hydration has merged everything it read.
    return new Promise((resolve) => {
      hydrationWriteWaiters.push({ override, resolve });
    });
  }
  if (!sessionHydrated && hasSessionStorage()) {
    // Memory does not hold the stored state yet; writing it would erase that.
    sessionPersistDirty = true;
    return Promise.resolve(false);
  }
  return persistSessionValues(() => {
    const values = typeof override === 'function' ? override() : override || {};
    return values ? Object.assign(runSessionSnapshot(), values) : null;
  });
}

// A popup restored after a worker restart for the stored run, on that run's
// stored tab, before the first poll says whether that run is still the host's.
// It is out of capture scope, but kept: the poll either confirms the run on
// that tab, which makes the popup live again, or retires it with the run.
function isUnconfirmedRunPopup(tabId) {
  if (runStatePolled || Number.isInteger(activeRunTabId)) return false;
  const entry = trackedPopups.get(tabId);
  return Boolean(
    entry &&
      entry.openedByRun === true &&
      boundRunId &&
      entry.runId === boundRunId &&
      boundRunId !== revokedRunId &&
      popupReachesTab(tabId, boundRunTabId)
  );
}

// Forget popups whose owner has ended, so they are neither captured nor
// restored from session storage later.
function pruneOrphanedPopups() {
  const revoked = [];
  for (const [childTabId, entry] of Array.from(trackedPopups)) {
    if (!isLivePopup(childTabId) && !isUnconfirmedRunPopup(childTabId)) {
      trackedPopups.delete(childTabId);
      revoked.push([childTabId, entry]);
    }
  }
  if (!revoked.length) return false;
  void persistRunSnapshot();
  // The worker already drops their evidence; also tell each popup to stop, so
  // its input listeners and run observer detach in the page itself.
  for (const [childTabId, entry] of revoked) revokeLeftPopup(childTabId, entry);
  return true;
}

// A popup that left tracking stops capture in the page unless it is still in
// scope. One that left the run clears the run's captions either way: still
// owning a recording keeps its capture, never the run's captions.
function revokeLeftPopup(tabId, entry) {
  if (!isCaptureTab(tabId)) revokeCaptureInTab(tabId);
  else if (entry && entry.openedByRun === true && !isRunTab(tabId)) clearRunInTab(tabId);
}

// Also clears the run's captions in the page: a popup that left the run keeps
// none, even with the side panel closed and no poll to send it an empty list.
// Never sent to the run's own tab, which keeps its final captions.
function revokeCaptureInTab(tabId) {
  sendTabMessages(tabId, [{ type: 'SET_RECORDING', active: false }]);
  clearRunInTab(tabId);
}

// The run leaves this tab: its run observer stops and its captions clear.
function clearRunInTab(tabId) {
  sendTabMessages(tabId, [
    { type: 'SET_RUN_ACTIVE', active: false },
    { type: 'COPILOT_CLEAR_HIGHLIGHTS' },
  ]);
}

// Run popups a recording keeps in tracking after the run leaves them: each
// still shows the run's captions, and no poll may follow to clear them. The
// outermost change of the run tab collects them before it and clears them
// after it, once.
let runLossBefore = null;

function withRunOwnershipChange(fn) {
  if (runLossBefore) return fn();
  runLossBefore = Array.from(trackedPopups.keys()).filter((id) => isRunTab(id));
  try {
    return fn();
  } finally {
    const before = runLossBefore;
    runLossBefore = null;
    for (const id of before) {
      if (trackedPopups.has(id) && !isRunTab(id)) clearRunInTab(id);
    }
  }
}

function sendTabMessages(tabId, msgs) {
  for (const msg of msgs) {
    try {
      chrome.tabs.sendMessage(tabId, msg, () => {
        void (chrome.runtime && chrome.runtime.lastError);
      });
    } catch (e) {}
  }
}

function isTabAuthPaused(tabId) {
  return Boolean(Number.isInteger(tabId) && authPauseByTab.has(tabId));
}

function notifyTabAuthPaused(tabId, paused) {
  if (!Number.isInteger(tabId)) return;
  try {
    chrome.tabs.sendMessage(
      tabId,
      { type: 'SET_AUTH_PAUSED', paused: Boolean(paused) },
      () => {
        void (chrome.runtime && chrome.runtime.lastError);
      }
    );
  } catch (e) {}
}

function setActiveRunTab(tabId) {
  withRunOwnershipChange(() => applyActiveRunTab(tabId));
}

function applyActiveRunTab(tabId) {
  const prevTabId = activeRunTabId;
  const nextTabId = Number.isInteger(tabId) ? tabId : null;
  activeRunTabId = nextTabId;
  if (Number.isInteger(nextTabId)) {
    setLastRun(boundRunId, nextTabId, false);
    setBoundRun(boundRunId, nextTabId);
  }
  if (prevTabId !== nextTabId) {
    runEpoch += 1;
    pruneOrphanedPopups();
  }
  // A former run tab outside every remaining scope stops recording in the page
  // too (it also gets SET_RUN_ACTIVE false below).
  if (Number.isInteger(prevTabId) && prevTabId !== nextTabId && !isCaptureTab(prevTabId)) {
    sendRecordingToTab(prevTabId, false);
  }
  if (Number.isInteger(prevTabId) && prevTabId !== nextTabId) {
    try {
      chrome.tabs.sendMessage(
        prevTabId,
        { type: 'SET_RUN_ACTIVE', active: false },
        () => {
          void (chrome.runtime && chrome.runtime.lastError);
        }
      );
    } catch (e) {}
  }
  if (Number.isInteger(activeRunTabId)) {
    try {
      chrome.tabs.sendMessage(
        activeRunTabId,
        { type: 'SET_RUN_ACTIVE', active: true },
        () => {
          void (chrome.runtime && chrome.runtime.lastError);
        }
      );
    } catch (e) {}
    // The recording broadcast went out before this tab became the run tab;
    // without it the page keeps its DOM listeners off until it reloads.
    if (recording && prevTabId !== nextTabId) sendRecordingToTab(activeRunTabId, true);
    // Popups restored for this run come back into scope with its tab.
    if (prevTabId !== nextTabId) {
      for (const [childTabId, entry] of trackedPopups) {
        if (entry.openedByRun !== true || !isLivePopup(childTabId)) continue;
        try {
          chrome.tabs.sendMessage(
            childTabId,
            { type: 'SET_RUN_ACTIVE', active: true },
            () => {
              void (chrome.runtime && chrome.runtime.lastError);
            }
          );
        } catch (e) {}
        if (recording) sendRecordingToTab(childTabId, true);
      }
    }
  }
}

// Revoke a run whose tab, or a tab it was being bound to, closed: it keeps no
// tab, no popups and no binding in flight until a new run ID starts. The
// revocation, the cleared tab and the pruned popups are written together.
// `closedTabId` is the tab whose closing revoked it, if any.
function revokeRun(runId, closedTabId) {
  if (!runId) return;
  // The run's tabs that stay open lose its captions as well as its observer.
  const roots = new Set();
  if (Number.isInteger(activeRunTabId)) roots.add(activeRunTabId);
  if (boundRunId === runId && Number.isInteger(boundRunTabId)) roots.add(boundRunTabId);
  if (lastRunId === runId && Number.isInteger(lastRunTabId)) roots.add(lastRunTabId);
  const activeBefore = activeRunTabId;
  revokedRunId = runId;
  // A poll in flight for it is superseded. The revocation a worker restores
  // while loading session state comes before any poll reads the host.
  if (sessionHydrated) copilotSyncSeq += 1;
  // Its tab keeps no final captions either, even if the host later reports
  // the run finished.
  if (lastRunId === runId) {
    lastRunId = null;
    lastRunTabId = null;
    lastRunConfirmedTerminal = false;
  }
  for (const pending of pendingBinds) {
    if (pending.runId === runId) pending.closed = true;
  }
  if (boundRunId === runId) boundRunTabId = null;
  if (Number.isInteger(activeRunTabId)) setActiveRunTab(null);
  pruneOrphanedPopups();
  for (const tabId of roots) {
    if (tabId === closedTabId || tabsClosedBeforeHydration.has(tabId)) continue;
    // setActiveRunTab already stopped the active tab's run observer.
    if (tabId === activeBefore) sendTabMessages(tabId, [{ type: 'COPILOT_CLEAR_HIGHLIGHTS' }]);
    else clearRunInTab(tabId);
  }
  void persistRevocation();
}

// Write the revocation, the bound run with no tab, the cleared last-run tab
// and the popups together. Resolves true once stored; on failure the next
// poll for the run retries it.
async function persistRevocation() {
  if (!revokedRunId) return true;
  return persistRunSnapshot();
}

// Bind the Co-Pilot run to a tab: the explicit tab, the tab already bound, or
// else the active http(s) tab of the side panel's own window. With no window
// ID, or no such tab in that window, the run stays unbound: never a tab of
// another window, and never a tab whose URL is unknown.
function setBoundRun(runId, tabId) {
  const nextRunId = typeof runId === 'string' && runId ? runId : null;
  const nextTabId = nextRunId && Number.isInteger(tabId) ? tabId : null;
  if (nextRunId === boundRunId && nextTabId === boundRunTabId) return;
  boundRunId = nextRunId;
  boundRunTabId = nextTabId;
  void persistRunSnapshot();
}

// The run captures a tab only once that binding is stored: a worker restarted
// after a failed write would otherwise not know the run already has a tab, and
// could bind it to another. Resolves to the run tab, or null when unbound.
// `generation` is the run change the caller's run was current for, and
// `syncSeq` (if given) the poll that asked for this binding: once any newer
// poll starts, that poll decides the run tab and this binding lands nowhere,
// unless that poll left the run tab to this binding (see below).
async function bindRunTab(runId, tabId, generation, syncSeq) {
  const currentTabId = () => (Number.isInteger(activeRunTabId) ? activeRunTabId : null);
  const pending = { runId, tabId, closed: false, generation, syncSeq };
  const superseded = () => !pendingBindCanLand(pending);
  const decided = () => {
    if (pending.syncSeq !== undefined) {
      runTabDecisionSeq = Math.max(runTabDecisionSeq, pending.syncSeq);
    }
  };
  if (superseded()) return currentTabId();
  if (boundRunId === runId && boundRunTabId === tabId) {
    decided();
    setActiveRunTab(tabId);
    return tabId;
  }
  // One first binding per run at a time: a second window polling the same
  // unbound run while its first binding is in flight never binds another tab.
  // That poll leaves the run tab to the binding in flight, which may still
  // land. A run that already has a tab is never handed to an older rebind: the
  // newer poll decides its tab, and the older rebind is superseded.
  for (const other of pendingBinds) {
    if (
      boundRunTabId === null &&
      other.runId === runId &&
      other.tabId !== tabId &&
      !other.closed &&
      other.generation === runChangeGeneration
    ) {
      if (syncSeq !== undefined && other.syncSeq !== undefined) {
        other.syncSeq = Math.max(other.syncSeq, syncSeq);
      }
      return currentTabId();
    }
  }
  const prevTabId = activeRunTabId;
  // Every binding, a run's first tab or a rebind away from its tab, is written
  // twice: first proposed, with the binding in force (the run's tab, or no
  // tab) stored beside it, then committed. The run takes the new tab only
  // once the commit is stored, so a restarted worker always restores the
  // binding the run is on, never a proposal this worker abandoned.
  // The tab is stored as the run's last-run tab in the same writes.
  const binding = {
    [SESSION_BOUND_RUN_KEY]: { runId, tabId },
    [SESSION_LAST_RUN_KEY]: { runId, tabId, confirmedTerminal: false },
  };
  // A newer run change or poll started, or the run ended, changed, was
  // revoked, bound elsewhere or lost this tab: this bind lands nowhere.
  const canLand = () =>
    !superseded() &&
    !pending.closed &&
    copilotRunActive &&
    boundRunId === runId &&
    runId !== revokedRunId &&
    activeRunTabId === prevTabId;
  pendingBinds.add(pending);
  let stored;
  try {
    // Dropped, never written, if superseded while earlier writes settle.
    stored = await persistRunSnapshot(() => {
      if (!canLand()) return null;
      pending.proposed = true;
      return Object.assign({}, binding, {
        [SESSION_COMMITTED_RUN_KEY]: { runId: boundRunId, tabId: boundRunTabId },
      });
    });
    // A proposal that failed to store leaves the binding in force there.
    if (!stored) pending.proposed = false;
    // The proposed tab closed while its proposal was being written, and it
    // is stored: a restarted worker reads the run proposed for a closed tab
    // and revokes it, so this worker does too, even if a newer poll
    // superseded this bind (see closeTabState). Had it failed, the run would
    // stay on its tab here, as storage holds it.
    if (stored && pending.closed && boundRunId === runId && runId !== revokedRunId) {
      revokeRun(runId, tabId);
    }
    if (stored && canLand()) return await commitBinding(pending, binding, prevTabId);
  } finally {
    pendingBinds.delete(pending);
  }
  // A proposal that landed after the run moved on is overwritten with the
  // whole state still in force; until then the binding in force stored
  // beside it is what a restarted worker restores.
  if (stored) void persistRunSnapshot();
  return currentTabId();
}

// The second write of a binding (see bindRunTab): the new tab, stored as the
// binding in force. From here on the binding is committed: polls that start
// meanwhile wait for it (runCommitSettled) instead of superseding it, and it
// lands unless the run is revoked, changes or loses the new tab. The run
// takes the tab only once this write is stored; if it fails, the run stays
// on its tab (or unbound), as a restarted worker would read it.
// The run's old tab closing once this write has started defers to it
// (closeTabState): once it is stored, the run is on its new tab, as a
// restarted worker would read it; if it fails, storage still holds the closed
// tab, and the run is revoked here as a restarted worker would revoke it. The
// old tab closing while the write still waits behind others revokes the run
// at once, and the write is dropped.
function commitBinding(pending, binding, prevTabId) {
  const { runId, tabId } = pending;
  pending.commitQueued = true;
  const holds = () =>
    pendingBindCanLand(pending) &&
    !pending.closed &&
    boundRunId === runId &&
    runId !== revokedRunId;
  const currentTabId = () => (Number.isInteger(activeRunTabId) ? activeRunTabId : null);
  return holdingRunCommit(async () => {
    const committed = await persistRunSnapshot(() => {
      if (!holds()) return null;
      pending.committing = true;
      return Object.assign({}, binding, { [SESSION_COMMITTED_RUN_KEY]: null });
    });
    if (!committed || !holds()) {
      // The write correcting storage stores the binding in force, not the proposal.
      pending.proposed = false;
      if (pending.oldTabClosed && boundRunId === runId && runId !== revokedRunId) {
        revokeRun(runId, prevTabId);
      } else if (!committed && !pending.closed && runId !== revokedRunId) {
        // A revoked run's revocation is already being written.
        void persistRunSnapshot();
      }
      return currentTabId();
    }
    // The run's old tab closed meanwhile and left it with no active tab.
    const tabLeft = pending.oldTabClosed && activeRunTabId === null;
    // A run that stopped meanwhile still keeps the tab storage now holds;
    // the next poll that finds it running activates it.
    if (!copilotRunActive || (activeRunTabId !== prevTabId && !tabLeft)) {
      boundRunTabId = tabId;
      setLastRun(runId, tabId, false);
      return currentTabId();
    }
    if (pending.syncSeq !== undefined) {
      runTabDecisionSeq = Math.max(runTabDecisionSeq, pending.syncSeq);
    }
    withRunOwnershipChange(() => {
      boundRunTabId = tabId;
      setActiveRunTab(tabId);
    });
    return tabId;
  });
}

// Whether a binding in flight can still land: no newer run change started,
// and no newer poll took over the run tab (a poll that left it to this
// binding moved its syncSeq forward), unless its commit is in flight.
function pendingBindCanLand(pending) {
  // A committed binding lands whatever polls started since: they wait for it.
  if (pending.commitQueued) return pending.generation === runChangeGeneration;
  return !(
    pending.generation !== runChangeGeneration ||
    isOlderRunTabPoll(pending.syncSeq) ||
    (pending.syncSeq !== undefined && pending.syncSeq !== copilotSyncSeq)
  );
}

function isOlderRunTabPoll(syncSeq) {
  return syncSeq !== undefined && syncSeq < runTabDecisionSeq;
}

// Run `commit`, the second write of a run change or binding, as the commit in
// flight: polls that start meanwhile wait for it (runCommitSettled), so none
// decides the run tab from memory that storage is about to contradict.
async function holdingRunCommit(commit) {
  let settle;
  runCommitSettled = new Promise((resolve) => {
    settle = resolve;
  });
  try {
    return await commit();
  } finally {
    runCommitSettled = null;
    settle();
  }
}

// The second write of a run change (see resolveAndSetActiveRunTab): the new
// run, stored as the binding in force. Once it is stored, `take` makes memory
// take the new run, before any waiting poll or later write runs; resolves
// true then. On failure the previous run stays bound, as a restarted worker
// would read it, and the next poll writes it again.
function commitRunChange(change, generation, take) {
  return holdingRunCommit(async () => {
    const committed = await persistRunSnapshot(() =>
      generation === runChangeGeneration
        ? Object.assign({}, change, { [SESSION_COMMITTED_RUN_KEY]: null })
        : null
    );
    if (!committed) {
      void persistRunSnapshot();
      return false;
    }
    take();
    return true;
  });
}

async function resolveAndSetActiveRunTab(explicitTabId, windowId, runId, syncSeq) {
  // A run whose tab closed is never rebound, not even to an explicit tab.
  if (typeof runId === 'string' && runId && runId === revokedRunId) {
    if (Number.isInteger(activeRunTabId)) setActiveRunTab(null);
    pruneOrphanedPopups();
    // A revocation whose write failed is written again: the run stays revoked
    // here either way, but a restarted worker knows only what was stored.
    if (persistedRevokedRunId !== revokedRunId) await persistRevocation();
    return null;
  }
  if (boundRunId !== runId) {
    // A different run inherits neither the previous run's tab nor its popups,
    // including popups restored after a worker restart. Only popups this
    // worker's live recording opened stay.
    if (Number.isInteger(activeRunTabId)) setActiveRunTab(null);
    pruneOrphanedPopups();
    const nextRunId = typeof runId === 'string' && runId ? runId : null;
    const generation = ++runChangeGeneration;
    // A newer change or poll supersedes this one (a newer poll may have
    // confirmed the previous run on its tab), and so does the run ending.
    const current = () =>
      generation === runChangeGeneration &&
      (syncSeq === undefined || syncSeq === copilotSyncSeq) &&
      copilotRunActive;
    const change = {
      [SESSION_BOUND_RUN_KEY]: nextRunId ? { runId: nextRunId, tabId: null } : null,
    };
    // A change away from a run's tab is written twice, like a rebind: first
    // proposed, with that binding stored as the one in force, then committed.
    const replacesTab = Boolean(boundRunId) && Number.isInteger(boundRunTabId);
    const stored = await persistRunSnapshot(() =>
      current() ? Object.assign({}, change, committedRunOverride()) : null
    );
    // Until the new run and the revoked popups are stored, the previous run
    // stays bound (with no active tab), so every later poll retries the
    // cleanup and the combined write. A write this change no longer holds is
    // overwritten with the state in force.
    if (!stored || !current()) {
      if (stored) void persistRunSnapshot();
      return null;
    }
    const take = () => {
      // Whatever tab the previous run activated meanwhile is not the new run's.
      if (Number.isInteger(activeRunTabId)) setActiveRunTab(null);
      if (boundRunId !== nextRunId) {
        boundRunId = nextRunId;
        boundRunTabId = null;
        pruneOrphanedPopups();
      }
    };
    if (!replacesTab) take();
    else if (!(await commitRunChange(change, generation, take))) return null;
    if (boundRunId !== runId) return null;
  }
  const generation = runChangeGeneration;
  if (Number.isInteger(explicitTabId)) {
    return bindRunTab(runId, explicitTabId, generation, syncSeq);
  }
  // Re-assert SET_RUN_ACTIVE in case the tab was already open before run start.
  // After a failed sync or a worker restart, the run returns to the tab it was
  // bound to, never to whatever tab is active now.
  const keptTabId = Number.isInteger(activeRunTabId) ? activeRunTabId : boundRunTabId;
  if (Number.isInteger(keptTabId)) {
    return bindRunTab(runId, keptTabId, generation, syncSeq);
  }
  if (!Number.isInteger(windowId)) return null;
  const matchId = await new Promise((resolve) => {
    try {
      chrome.tabs.query({ active: true, windowId }, (tabs) => {
        void (chrome.runtime && chrome.runtime.lastError);
        const match = (tabs || []).find(
          (t) =>
            t &&
            Number.isInteger(t.id) &&
            t.windowId === windowId &&
            extractHostname(t.url)
        );
        resolve(match ? match.id : null);
      });
    } catch (e) {
      resolve(null);
    }
  });
  // The run ended, changed or lost its tab while the query ran.
  if (
    !Number.isInteger(matchId) ||
    generation !== runChangeGeneration ||
    isOlderRunTabPoll(syncSeq) ||
    !copilotRunActive ||
    boundRunId !== runId ||
    (runId && runId === revokedRunId) ||
    Number.isInteger(activeRunTabId) ||
    Number.isInteger(boundRunTabId)
  ) {
    return Number.isInteger(activeRunTabId) ? activeRunTabId : null;
  }
  return bindRunTab(runId, matchId, generation, syncSeq);
}

function serializeAuthPauses() {
  return Array.from(authPauseByTab.values());
}

function getActiveAuthPause(tabId) {
  if (Number.isInteger(tabId) && authPauseByTab.has(tabId)) {
    return authPauseByTab.get(tabId);
  }
  if (Number.isInteger(activeRunTabId) && authPauseByTab.has(activeRunTabId)) {
    return authPauseByTab.get(activeRunTabId);
  }
  const list = serializeAuthPauses();
  return list.length ? list[list.length - 1] : null;
}

function persistSession(key, value) {
  void persistSessionValues({ [key]: value });
}

// Several keys in one write, so a partial failure cannot keep some and lose
// the rest. `values` may be a function that builds them when the write's
// turn comes (see sessionWriteQueue); one returning null drops the write.
// Resolves true once stored (or with no session storage at all), false if
// the write failed or was dropped.
function persistSessionValues(values) {
  const build = typeof values === 'function' ? values : () => values;
  sessionWritesInFlight += 1;
  const write = sessionWriteQueue.then(async () => {
    const built = build();
    if (!built) return false;
    const clearing = proposalClearedBy(built);
    if (clearing) clearingProposal = clearing;
    const ok = await writeSessionValues(built);
    if (ok && SESSION_BOUND_RUN_KEY in built) storedProposedBinding = proposedBindingOf(built);
    if (clearing) {
      clearingProposal = null;
      if (!ok && clearing.closedDuringClear && boundRunId === clearing.runId && clearing.runId !== revokedRunId) {
        revokeRun(clearing.runId, clearing.tabId);
      }
    }
    if (SESSION_POPUPS_KEY in built) await settleStoredPopups(built[SESSION_POPUPS_KEY], ok);
    if (!(SESSION_BOUND_RUN_KEY in built)) return ok;
    if (ok && revokedRunId && built[SESSION_REVOKED_RUN_KEY] === revokedRunId) {
      persistedRevokedRunId = revokedRunId;
    }
    // Later writes land over this one; a failed write is retried, whole, by
    // the next poll.
    sessionPersistDirty = !ok;
    if (ok) {
      if (sessionWritesInFlight === 1) sessionWriteRetryNeeded = false;
    } else if (sessionWriteRetryNeeded && !sessionRetryQueued) {
      // An event arrived while this write was in flight: written once more.
      sessionWriteRetryNeeded = false;
      retryStaleSession();
    }
    return ok;
  });
  // The caller, awaiting `write` itself, resumes before the next write is
  // built, so a write it then issues sees what it took into memory.
  const settled = () => {
    sessionWritesInFlight -= 1;
  };
  sessionWriteQueue = write.then(settled, settled);
  return write;
}

// The stored proposal a write of `built` clears, as a new clearingProposal,
// or null: it overwrites the bound run, and neither the bound run it stores
// nor the committed one names the proposed run on the proposed tab (another
// run, or the proposed run on another tab or none). A write that stores the
// run on the proposed tab, proposed or committed, clears nothing.
function proposalClearedBy(built) {
  const proposal = storedProposedBinding;
  if (!proposal || !(SESSION_BOUND_RUN_KEY in built)) return null;
  const names = (b) => Boolean(b) && b.runId === proposal.runId && b.tabId === proposal.tabId;
  if (names(built[SESSION_BOUND_RUN_KEY]) || names(built[SESSION_COMMITTED_RUN_KEY])) return null;
  return { runId: proposal.runId, tabId: proposal.tabId, closedDuringClear: false };
}

// Track the popups storage holds after a write of `popups`. A failed write
// that lets a stored popup go leaves it in storage, where a restarted worker
// could restore it if its tab later loads a web page again: the stored popups
// are removed instead, if storage allows that, and the next event writes the
// ones still tracked again (retryStaleSession). Runs in the write's turn.
async function settleStoredPopups(popups, ok) {
  const ids = (Array.isArray(popups) ? popups : [])
    .map((e) => e && e.childTabId)
    .filter((id) => Number.isInteger(id));
  if (ok) {
    storedPopupIds = new Set(ids);
    return;
  }
  const kept = new Set(ids);
  if (!Array.from(storedPopupIds).some((id) => !kept.has(id))) return;
  if (await removeSessionKeys([SESSION_POPUPS_KEY])) storedPopupIds = new Set();
}

function removeSessionKeys(keys) {
  try {
    if (chrome && chrome.storage && chrome.storage.session && typeof chrome.storage.session.remove === 'function') {
      const p = chrome.storage.session.remove(keys);
      if (p && typeof p.then === 'function') return p.then(() => true, () => false);
    }
  } catch (e) {}
  return Promise.resolve(false);
}

function writeSessionValues(values) {
  try {
    if (chrome && chrome.storage && chrome.storage.session && typeof chrome.storage.session.set === 'function') {
      const p = chrome.storage.session.set(values);
      if (p && typeof p.then === 'function') return p.then(() => true, () => false);
    }
  } catch (e) {
    return Promise.resolve(false);
  }
  return Promise.resolve(true);
}

// Write the whole run state again after a failed or overwritten write.
// Resolves true once stored. With nothing failed yet but a write (or its
// fallback remove, or a retry) in flight, that write is retried once if it
// fails, as for an event (retryStaleSession).
async function retrySessionPersist() {
  if (!sessionPersistDirty) {
    if (sessionRetryQueued || sessionWritesInFlight > 0) sessionWriteRetryNeeded = true;
    return true;
  }
  return persistRunSnapshot();
}

// After a failed write, a tab or runtime event writes the whole run state
// again, without waiting for it: storage drops a popup this worker let go
// (or holds whatever else memory changed) as soon as storage takes writes
// again, not only at the next poll.
// Before the stored state has loaded (the startup read failed), a write left
// waiting or a popup evicted meanwhile (tabsEvictedBeforeHydration) reads it
// again first: that cleanup lives only in memory until the merged state is
// written, and a second restart would otherwise restore the popup.
// An event that finds a read already in flight may have changed memory after
// that read was issued: if it fails, the state is read once more (only once
// per batch of such events, so storage that stays broken is not read in a
// loop). Likewise, an event that finds a write (or its fallback remove, or
// the retry itself) in flight has the snapshot written once more if that
// write fails.
function retryStaleSession() {
  if (sessionHydrating) return;
  if (!sessionHydrated) {
    if (!sessionPersistDirty && tabsEvictedBeforeHydration.size === 0) return;
    if (sessionRetryQueued || hydrationPromise) sessionHydrateRetryNeeded = true;
    if (sessionRetryQueued) return;
    sessionRetryQueued = true;
    const loaded = (ok) => {
      sessionRetryQueued = false;
      const again = ok || sessionHydrateRetryNeeded;
      sessionHydrateRetryNeeded = false;
      if (again) retryStaleSession();
    };
    ensureSessionHydrated().then(loaded, () => loaded(false));
    return;
  }
  if (sessionRetryQueued || !sessionPersistDirty) {
    if (sessionRetryQueued || sessionWritesInFlight > 0) sessionWriteRetryNeeded = true;
    return;
  }
  sessionRetryQueued = true;
  const done = (ok) => {
    sessionRetryQueued = false;
    if (ok !== true && sessionWriteRetryNeeded && sessionPersistDirty) {
      sessionWriteRetryNeeded = false;
      retryStaleSession();
    }
  };
  retrySessionPersist().then(done, done);
}

function hasSessionStorage() {
  try {
    return Boolean(
      chrome &&
        chrome.storage &&
        chrome.storage.session &&
        typeof chrome.storage.session.get === 'function'
    );
  } catch (e) {
    return false;
  }
}

// Restore session state once per worker start. Every handler that binds,
// checks or revokes the run tab awaits this first, so a worker restarted by an
// event never binds a tab before it knows which run is revoked or bound.
// Resolves true once the stored state is known, false if the read failed.
function hydrateSessionState() {
  try {
    if (chrome && chrome.storage && chrome.storage.session && typeof chrome.storage.session.get === 'function') {
      const p = chrome.storage.session.get([
        SESSION_POPUPS_KEY,
        SESSION_AUTH_KEY,
        SESSION_REVOKED_RUN_KEY,
        SESSION_BOUND_RUN_KEY,
        SESSION_LAST_RUN_KEY,
        SESSION_COMMITTED_RUN_KEY,
      ]);
      if (p && typeof p.then === 'function') {
        return p.then(async (data) => {
          // A stored run tab or popup (or a popup's opener) closed before
          // this worker started sent it no close event: it counts as closed
          // while the stored state was unknown, so its run is revoked and its
          // popups, and every popup they opened, stay out of scope.
          // A stored popup on a browser page left scope as it would have
          // live (handleTabUpdated), with every popup it opened.
          const { closed, browserPage } = await storedTabsState(storedTabIds(data));
          for (const id of closed) tabsClosedBeforeHydration.add(id);
          for (const id of browserPage) tabsEvictedBeforeHydration.add(id);
          sessionHydrating = true;
          hydrationWriteWaiters = [];
          try {
            mergeStoredSession(data);
          } finally {
            sessionHydrating = false;
            const waiters = hydrationWriteWaiters;
            hydrationWriteWaiters = null;
            // One write of the merged state for every write asked for meanwhile.
            if (waiters.length) {
              const written = persistSessionValues(runSessionSnapshot());
              for (const w of waiters) w.resolve(written);
            }
          }
          return true;
        }).catch(() => false);
      }
    }
  } catch (e) {
    return Promise.resolve(false);
  }
  return Promise.resolve(true);
}

// The stored binding a restarted worker restores. A bound run stored with the
// binding in force was only proposed: its write was superseded, or the worker
// stopped before memory took it. The binding in force is the one restored.
function storedBinding(data) {
  const committed = data && data[SESSION_COMMITTED_RUN_KEY];
  const bound =
    committed && typeof committed.runId === 'string' && committed.runId
      ? committed
      : data && data[SESSION_BOUND_RUN_KEY];
  return bound && typeof bound === 'object' ? bound : {};
}

// The tab an unresolved rebind of the stored run proposed: storage holds it
// beside the binding in force, and the worker that wrote it revoked the run if
// it closed. Null when there is none.
function storedProposedTabId(data) {
  const proposal = proposedBindingOf(data);
  return proposal ? proposal.tabId : null;
}

// The unresolved proposal in stored (or written) values, { runId, tabId }, or
// null.
function proposedBindingOf(data) {
  const committed = data && data[SESSION_COMMITTED_RUN_KEY];
  const proposed = data && data[SESSION_BOUND_RUN_KEY];
  if (!committed || typeof committed.runId !== 'string' || !committed.runId) return null;
  if (!proposed || proposed.runId !== committed.runId) return null;
  if (!Number.isInteger(proposed.tabId) || proposed.tabId === committed.tabId) return null;
  return { runId: proposed.runId, tabId: proposed.tabId };
}

// The tabs the stored state names: the bound run's tab, the tab a rebind of
// it proposed, and each restored popup and its opener.
function storedTabIds(data) {
  const ids = new Set();
  const tabId = storedBinding(data).tabId;
  if (Number.isInteger(tabId)) ids.add(tabId);
  const proposedTabId = storedProposedTabId(data);
  if (Number.isInteger(proposedTabId)) ids.add(proposedTabId);
  if (data && Array.isArray(data[SESSION_POPUPS_KEY])) {
    for (const e of data[SESSION_POPUPS_KEY]) {
      if (!e) continue;
      if (Number.isInteger(e.childTabId)) ids.add(e.childTabId);
      if (Number.isInteger(e.parentTabId)) ids.add(e.parentTabId);
    }
  }
  return Array.from(ids);
}

// Which of the given tabs are no longer open, and which are open on a browser
// page: one query for every open tab, or, if that query fails, each tab
// looked up in turn.
async function storedTabsState(ids) {
  const closed = [];
  const browserPage = [];
  if (!ids.length) return { closed, browserPage };
  const open = await new Promise((resolve) => {
    try {
      if (!(chrome && chrome.tabs && typeof chrome.tabs.query === 'function')) {
        resolve(null);
        return;
      }
      chrome.tabs.query({}, (tabs) => {
        const failed = chrome.runtime && chrome.runtime.lastError;
        resolve(
          !failed && Array.isArray(tabs)
            ? new Map(tabs.filter(Boolean).map((t) => [t.id, t]))
            : null
        );
      });
    } catch (e) {
      resolve(null);
    }
  });
  for (const id of ids) {
    const tab = open ? open.get(id) : await openTab(id);
    if (!tab) closed.push(id);
    else if (tab !== UNKNOWN_TAB && isHiddenOrBrowserPage(tab)) browserPage.push(id);
  }
  return { closed, browserPage };
}

// Whether an open tab is on a browser page: one Chrome names, or one whose
// page it hides altogether (with host access to web pages only, it names
// neither url nor pendingUrl of a browser page), as handleTabUpdated reads a
// live tab.
function isHiddenOrBrowserPage(tab) {
  const url = [tab.url, tab.pendingUrl].find((u) => typeof u === 'string' && u);
  return !url || isBrowserPageUrl(url);
}

const UNKNOWN_TAB = Object.freeze({});

// The tab, if still open. Chrome rejects (or reports no tab) for one that
// closed; with no way to ask, the tab is assumed open, on no known page.
async function openTab(tabId) {
  try {
    if (!(chrome && chrome.tabs && typeof chrome.tabs.get === 'function')) return UNKNOWN_TAB;
    return (await chrome.tabs.get(tabId)) || null;
  } catch (e) {
    return null;
  }
}

// Merge the stored state into memory: the state a previous worker left, unless
// this worker has already changed it.
function mergeStoredSession(data) {
  storedProposedBinding = proposedBindingOf(data);
  const storedBound = storedBinding(data);
  const storedRunId =
    storedBound && typeof storedBound.runId === 'string' && storedBound.runId
      ? storedBound.runId
      : null;
  if (data && Array.isArray(data[SESSION_POPUPS_KEY])) {
    storedPopupIds = new Set(
      data[SESSION_POPUPS_KEY]
        .map((e) => e && e.childTabId)
        .filter((id) => Number.isInteger(id))
    );
    // A restored popup belongs only to the run it was opened for (a
    // legacy entry with no owner, to the stored run), never to a
    // recording: no recording survives a worker restart.
    trackedPopups = new Map(
      data[SESSION_POPUPS_KEY]
        .filter((e) => e && Number.isInteger(e.childTabId))
        .map((e) => [
          e.childTabId,
          Object.assign(
            {},
            e,
            'openedByRun' in e
              ? { openedByRun: e.openedByRun === true }
              : { openedByRun: true, runId: storedRunId },
            { recordingToken: null }
          ),
        ])
    );
    // A restored popup that loaded a browser page while the stored
    // state was unknown is the user's own, and so is every popup it
    // opened. The run's own tab is never one: a stale popup entry for
    // it is forgotten, but the popups it opened for the run stay.
    const runRootTabId =
      boundRunId !== null
        ? boundRunTabId
        : storedRunId && Number.isInteger(storedBound.tabId)
          ? storedBound.tabId
          : null;
    const staleRoot =
      Number.isInteger(runRootTabId) &&
      trackedPopups.has(runRootTabId) &&
      tabsEvictedBeforeHydration.has(runRootTabId);
    const dropped = new Set(
      Array.from(tabsEvictedBeforeHydration).filter(
        (id) => trackedPopups.has(id) && id !== runRootTabId
      )
    );
    // A popup that closed, or whose opener closed, is gone from scope with
    // every popup it opened.
    for (const entry of trackedPopups.values()) {
      if (
        tabsClosedBeforeHydration.has(entry.childTabId) ||
        tabsClosedBeforeHydration.has(entry.parentTabId)
      ) {
        dropped.add(entry.childTabId);
      }
    }
    for (let grew = dropped.size > 0; grew; ) {
      grew = false;
      for (const entry of trackedPopups.values()) {
        if (
          !dropped.has(entry.childTabId) &&
          entry.childTabId !== runRootTabId &&
          dropped.has(entry.parentTabId)
        ) {
          dropped.add(entry.childTabId);
          grew = true;
        }
      }
    }
    if (staleRoot) trackedPopups.delete(runRootTabId);
    if (dropped.size || staleRoot) {
      for (const id of dropped) trackedPopups.delete(id);
      void persistRunSnapshot();
      for (const id of dropped) {
        if (!tabsClosedBeforeHydration.has(id)) revokeCaptureInTab(id);
      }
    }
  }
  tabsEvictedBeforeHydration.clear();
  if (
    data &&
    typeof data[SESSION_REVOKED_RUN_KEY] === 'string' &&
    data[SESSION_REVOKED_RUN_KEY] &&
    revokedRunId === null
  ) {
    revokedRunId = data[SESSION_REVOKED_RUN_KEY];
    persistedRevokedRunId = revokedRunId;
  }
  const bound = storedBound;
  let restoredBound = false;
  if (
    bound &&
    typeof bound.runId === 'string' &&
    bound.runId &&
    boundRunId === null
  ) {
    boundRunId = bound.runId;
    boundRunTabId = Number.isInteger(bound.tabId) ? bound.tabId : null;
    if (!Number.isInteger(boundRunTabId)) {
      // A run stored with no tab may have lost a tab whose binding and
      // revocation writes both failed, which storage cannot tell from
      // a run not yet bound. It is revoked: a run that was still
      // unbound when the worker stopped binds no tab until a new run
      // ID starts.
      revokeRun(boundRunId);
    } else if (
      tabsClosedBeforeHydration.has(boundRunTabId) ||
      tabsClosedBeforeHydration.has(storedProposedTabId(data))
    ) {
      // Its tab, or the tab a rebind of it proposed, closed while the stored
      // state was unknown.
      revokeRun(boundRunId);
    }
    restoredBound =
      Number.isInteger(boundRunTabId) && boundRunId !== revokedRunId;
  }
  // The finished run's tab, unless a run was bound since this worker
  // started or that tab closed while the stored state was unknown.
  const last = data && data[SESSION_LAST_RUN_KEY];
  if (
    last &&
    typeof last.runId === 'string' &&
    last.runId &&
    Number.isInteger(last.tabId) &&
    lastRunId === null &&
    lastRunTabId === null
  ) {
    if (tabsClosedBeforeHydration.has(last.tabId) || last.runId === revokedRunId) {
      void persistRunSnapshot();
    } else {
      lastRunId = last.runId;
      lastRunTabId = last.tabId;
      lastRunConfirmedTerminal = last.confirmedTerminal === true;
    }
  }
  // A run still bound to a tab last ran on that tab, whatever an older
  // last-run write left behind.
  if (
    restoredBound &&
    (lastRunId !== boundRunId || lastRunTabId !== boundRunTabId)
  ) {
    setLastRun(boundRunId, boundRunTabId, false);
  }
  tabsClosedBeforeHydration.clear();
  if (data && Array.isArray(data[SESSION_AUTH_KEY])) {
    authPauseByTab = new Map(
      data[SESSION_AUTH_KEY]
        .filter((e) => e && e.paused && Number.isInteger(e.tabId))
        .map((e) => [e.tabId, e])
    );
    setBadge(recording);
  }
}

let sessionHydrated = false;
let hydrationPromise = null;
const tabsClosedBeforeHydration = new Set();
const tabsEvictedBeforeHydration = new Set();

// A failed read is not cached: the next caller reads again, and until a read
// succeeds no run tab is bound.
function ensureSessionHydrated() {
  // With no session storage there is nothing to restore.
  if (!sessionHydrated && !hasSessionStorage()) sessionHydrated = true;
  if (sessionHydrated) return Promise.resolve(true);
  if (!hydrationPromise) {
    hydrationPromise = hydrateSessionState().then((ok) => {
      if (ok) sessionHydrated = true;
      else hydrationPromise = null;
      return ok;
    });
  }
  return hydrationPromise;
}

// The recording token stays in memory: it is neither stored nor shown.
function serializePopups() {
  return Array.from(trackedPopups.values(), (entry) => {
    const out = Object.assign({}, entry);
    delete out.recordingToken;
    return out;
  });
}

function getActivePopupSummary() {
  const list = serializePopups();
  return list.length ? list[list.length - 1] : null;
}

async function focusParentTab(entry) {
  if (!entry || !Number.isInteger(entry.parentTabId)) return false;
  try {
    if (chrome && chrome.tabs && typeof chrome.tabs.update === 'function') {
      await chrome.tabs.update(entry.parentTabId, { active: true });
    }
    if (
      Number.isInteger(entry.parentWindowId) &&
      chrome &&
      chrome.windows &&
      typeof chrome.windows.update === 'function'
    ) {
      await chrome.windows.update(entry.parentWindowId, { focused: true });
    }
    return true;
  } catch (e) {
    return false;
  }
}

// Why `opener` may own a popup right now, or null if it may not. Two scopes
// are the same only on the same recording and run epochs and opener.
function openerScope(opener) {
  if (!Number.isInteger(opener)) return null;
  const viaRun = Number.isInteger(activeRunTabId) && opener === activeRunTabId;
  const viaRecording =
    recording &&
    ((Number.isInteger(recordingTabId) && opener === recordingTabId) ||
      isLivePopup(opener));
  if (!viaRun && !viaRecording) return null;
  return {
    opener,
    viaRun,
    viaRecording,
    recordingEpoch,
    runEpoch,
    runId: boundRunId,
    recordingToken,
  };
}

function sameOpenerScope(a, b) {
  return Boolean(
    a &&
      b &&
      a.opener === b.opener &&
      a.viaRun === b.viaRun &&
      a.viaRecording === b.viaRecording &&
      a.recordingEpoch === b.recordingEpoch &&
      a.runEpoch === b.runEpoch &&
      a.runId === b.runId &&
      a.recordingToken === b.recordingToken
  );
}

function isPageOpenedTabUrl(url) {
  if (typeof url !== 'string' || !url || url === 'about:blank') return true;
  return isWebUrl(url);
}

function isWebUrl(url) {
  if (typeof url !== 'string' || !url) return false;
  try {
    const protocol = new URL(url).protocol;
    return protocol === 'http:' || protocol === 'https:';
  } catch (e) {
    return false;
  }
}

// Tabs opened from a capture tab, held until their first page shows a page
// opened them: tabId -> { tab, scope, heldSaves, admission }. Chrome gives
// the active tab as opener to every tab the browser opens beside it, too: one
// opened with + or Ctrl+T, a bookmark, or a URL typed with Alt+Enter, and the
// latter two name their web page from the start. So no URL admits a tab. Its
// first page does: one a page opened keeps that page's window.opener
// (window.open(url)), or names it as referrer (target=_blank links and
// window.open(url, '_blank', 'noopener')), and one the browser opened has
// neither. Saves a held tab makes first (a form posted into a blank named
// popup) wait in memory: they are sent if it is admitted and dropped if not.
const pendingPopups = new Map();
const MAX_HELD_SAVES = 20;

function handleOpenedTab(tab) {
  if (!hasActiveRun()) return;
  if (!tab || !Number.isInteger(tab.id) || !Number.isInteger(tab.openerTabId)) return;
  if (!isPageOpenedTabUrl(tab.pendingUrl) || !isPageOpenedTabUrl(tab.url)) return;
  const scope = openerScope(tab.openerTabId);
  if (!scope) return;
  pendingPopups.set(tab.id, { tab, scope, heldSaves: [], admission: null });
}

// Whether a held tab's first page (its CONTENT_READY) was opened by its opener.
async function isOpenedByPage(openerTabId, ready) {
  if (!ready) return false;
  if (ready.hasOpener === true) return true;
  const referrer = typeof ready.referrer === 'string' ? ready.referrer : '';
  if (!isWebUrl(referrer)) return false;
  try {
    const opener = await chrome.tabs.get(openerTabId);
    const openerUrl = opener && (opener.url || opener.pendingUrl);
    return isWebUrl(openerUrl) && new URL(openerUrl).origin === new URL(referrer).origin;
  } catch (e) {
    return false;
  }
}

// The held tab's first page decides: it joins, with the saves held for it, or
// is the user's own for good. It stays held while that is looked up, so saves
// that finish meanwhile are held too, not lost.
function admitPendingPopup(tabId, ready) {
  const pending = pendingPopups.get(tabId);
  if (!pending) return Promise.resolve(null);
  if (pending.admission) return pending.admission;
  pending.admission = (async () => {
    let entry = null;
    try {
      if (await isOpenedByPage(pending.tab.openerTabId, ready)) {
        entry = await trackOpenedChildTab(
          pending.tab,
          pending.scope,
          () => !pending.invalidated && pendingPopups.get(tabId) === pending
        );
      }
    } catch (e) {}
    if (pending.invalidated || pendingPopups.get(tabId) !== pending) {
      // Closed, or gone to a browser page, during the lookup.
      if (entry) evictTrackedPopup(tabId);
      return null;
    }
    pendingPopups.delete(tabId);
    if (entry && isCaptureTab(tabId)) {
      for (const record of pending.heldSaves) deliver(record);
    }
    return entry;
  })();
  return pending.admission;
}

// Whether the first URL Chrome names is a browser page (new tab, settings,
// another extension): a tab on one is the user's own, even if it began as a
// popup.
function isBrowserPageUrl(...urls) {
  const url = urls.find((u) => typeof u === 'string' && u);
  return Boolean(url) && !isPageOpenedTabUrl(url);
}

function handleTabUpdated(tabId, changeInfo, tab) {
  const url = [changeInfo && changeInfo.url, tab && tab.url, tab && tab.pendingUrl].find(
    (u) => typeof u === 'string' && u
  );
  if (isBrowserPageUrl(url)) {
    dropPendingPopup(tabId);
    evictPopupOnUpdate(tabId);
    return;
  }
  // With host access to every web page, Chrome names every page but a browser
  // page or about:blank. A popup that loads one has left the page it was
  // opened on, and whatever is typed into it next is the user's own. (A held
  // tab may show about:blank first; its first web page decides. Once that
  // page has reported in and is being admitted, it has left it too.)
  if (!url && changeInfo && changeInfo.status) {
    const pending = pendingPopups.get(tabId);
    if (pending && pending.admission) dropPendingPopup(tabId);
    evictPopupOnUpdate(tabId);
  }
}

// A held tab dropped while its admission may be in flight is never admitted.
function dropPendingPopup(tabId) {
  const pending = pendingPopups.get(tabId);
  if (!pending) return;
  pending.invalidated = true;
  pending.heldSaves = [];
  pendingPopups.delete(tabId);
}

// Before the stored popups load, the tab is remembered so it is not restored.
function evictPopupOnUpdate(tabId) {
  if (!sessionHydrated && Number.isInteger(tabId)) tabsEvictedBeforeHydration.add(tabId);
  evictTrackedPopup(tabId);
}

function handleContentReady(sender, sendResponse) {
  const replay =
    sender && sender.tab && Number.isInteger(sender.tab.id) ? highlightsForTab(sender.tab.id) : [];
  if (replay.length > 0) {
    try {
      chrome.tabs.sendMessage(
        sender.tab.id,
        {
          type: 'COPILOT_APPLY_HIGHLIGHTS',
          highlights: replay,
          forceScroll: false,
        },
        () => {
          void (chrome.runtime && chrome.runtime.lastError);
        }
      );
    } catch (e) {}
  }
  const senderTabId = sender && sender.tab && Number.isInteger(sender.tab.id) ? sender.tab.id : null;
  const isTrackedPopup = Number.isInteger(senderTabId) && isLivePopup(senderTabId);
  const runActiveForTab =
    (hasActiveRun() && Number.isInteger(activeRunTabId) && senderTabId === activeRunTabId) ||
    isTrackedPopup;
  sendResponse({
    active: recording && isCaptureTab(senderTabId),
    runActive: runActiveForTab,
    authPaused: isTabAuthPaused(senderTabId),
  });
}

// Popups it opened that a recording keeps lose the run's captions with it,
// the same as when it closes.
function evictTrackedPopup(tabId) {
  const entry = trackedPopups.get(tabId);
  if (!entry) return false;
  withRunOwnershipChange(() => {
    trackedPopups.delete(tabId);
    void persistRunSnapshot();
    pruneOrphanedPopups();
    revokeLeftPopup(tabId, entry);
  });
  return true;
}

// `createdScope`, for a tab admitted after it opened, is the scope it opened
// in: it joins only while that scope still holds, and while `isCurrent` (its
// held entry) still says it may.
async function trackOpenedChildTab(tab, createdScope, isCurrent) {
  // Never track popups or steal focus outside an active OpenAdapt run or recording.
  if (!hasActiveRun()) return null;
  if (!tab || !Number.isInteger(tab.id) || !Number.isInteger(tab.openerTabId)) return null;
  // Chrome also gives a tab the user opens with + or Ctrl+T the active tab as
  // its opener. Only a page-opened tab (blank, about:blank or http(s)) is a
  // popup; a new-tab or other browser page is the user's own tab.
  if (!isPageOpenedTabUrl(tab.pendingUrl) || !isPageOpenedTabUrl(tab.url)) return null;
  // Only popups opened by the run tab or the recording's tab (or, while
  // recording, by a popup already tracked) join the capture scope.
  const opener = tab.openerTabId;
  const scope = openerScope(opener);
  if (!scope || (createdScope && !sameOpenerScope(createdScope, scope))) {
    return null;
  }
  // The scope is taken when the popup opens; storage restore and the parent
  // lookup below may let it end, which the re-check after them catches.
  await ensureSessionHydrated();
  let parentWindowId = tab.windowId;
  try {
    if (chrome && chrome.tabs && typeof chrome.tabs.get === 'function') {
      const parent = await chrome.tabs.get(tab.openerTabId);
      if (parent && Number.isInteger(parent.windowId)) {
        parentWindowId = parent.windowId;
      }
    }
  } catch (e) {}
  // Recording stopped or restarted, or the run tab changed, during the lookup:
  // the popup joins only a scope that is still the one checked above.
  if (!sameOpenerScope(scope, openerScope(opener))) {
    return null;
  }
  if (isCurrent && !isCurrent()) return null;
  let childOrigin = null;
  const rawUrl = typeof tab.url === 'string' && tab.url ? tab.url : tab.pendingUrl;
  if (typeof rawUrl === 'string' && rawUrl) {
    try {
      const parsed = new URL(rawUrl);
      if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
        childOrigin = parsed.origin;
      }
    } catch (e) {}
  }
  // A popup opened by a run popup belongs to that run too, so it reaches the
  // run tab through its opener and ends with that run.
  const parentEntry = trackedPopups.get(opener);
  const inheritsRun = Boolean(parentEntry && parentEntry.openedByRun === true);
  const viaRun = scope.viaRun || inheritsRun;
  const runId = scope.viaRun ? scope.runId : inheritsRun ? parentEntry.runId : null;
  const entry = {
    childTabId: tab.id,
    childWindowId: Number.isInteger(tab.windowId) ? tab.windowId : null,
    childOrigin,
    parentTabId: tab.openerTabId,
    parentWindowId: Number.isInteger(parentWindowId) ? parentWindowId : null,
    focused: Boolean(tab.active),
    openedAt: Date.now(),
    openedByRun: viaRun,
    runId,
    recordingToken: scope.viaRecording ? scope.recordingToken : null,
  };
  trackedPopups.set(tab.id, entry);
  void persistRunSnapshot();
  try {
    chrome.tabs.sendMessage(
      tab.id,
      { type: 'SET_RUN_ACTIVE', active: true },
      () => {
        void (chrome.runtime && chrome.runtime.lastError);
      }
    );
  } catch (e) {}
  // The recording broadcast went out before this popup existed.
  if (recording) sendRecordingToTab(tab.id, true);
  return entry;
}

function clearAuthStateForTab(tabId) {
  if (!Number.isInteger(tabId) || !authPauseByTab.has(tabId)) return false;
  const entry = authPauseByTab.get(tabId);
  authPauseByTab.delete(tabId);
  persistSession(SESSION_AUTH_KEY, serializeAuthPauses());
  notifyTabAuthPaused(tabId, false);
  setBadge(recording);
  if (entry && entry.hostAcked) {
    void sendCopilotNative({
      type: 'COPILOT_AUTH_RESUMED',
      tab_id: entry.tabId,
      kind: entry.kind,
    });
  }
  return true;
}

async function handleClosedChildTab(tabId) {
  pendingPopups.delete(tabId);
  if (!(await ensureSessionHydrated()) && Number.isInteger(tabId)) {
    tabsClosedBeforeHydration.add(tabId);
  }
  clearAuthStateForTab(tabId);
  // Run popups a recording keeps once the run loses this tab clear their
  // captions too.
  const entry = withRunOwnershipChange(() => closeTabState(tabId));
  if (!entry) return false;
  return await focusParentTab(entry);
}

function closeTabState(tabId) {
  if (activeRunTabId === tabId) {
    activeRunTabId = null;
    runEpoch += 1;
  }
  // A tab closed while its binding was being written: the run never binds
  // it, nor any other tab, once storage may hold that binding.
  let closedPendingBind = false;
  // A binding a newer run change or poll superseded lands nowhere, so its tab
  // closing never revokes the run's newer tab. One being committed still
  // lands (see pendingBindCanLand).
  // The run's own tab closed while a rebind away from it is being committed
  // to a tab still open: that commit decides (see commitBinding).
  let committingAway = null;
  for (const pending of pendingBinds) {
    if (
      pending.committing &&
      !pending.closed &&
      pending.tabId !== tabId &&
      pending.runId === boundRunId &&
      boundRunTabId === tabId &&
      pendingBindCanLand(pending)
    ) {
      committingAway = pending;
    }
    if (pending.tabId !== tabId) continue;
    pending.closed = true;
    // A first binding stored with no tab is revoked on restart either way. A
    // rebind's proposal is revoked only if storage names it (below): one not
    // yet stored leaves the run on its tab, where a restarted worker keeps it,
    // unless the proposal is stored after all (bindRunTab revokes it then).
    if (
      pending.runId === boundRunId &&
      pendingBindCanLand(pending) &&
      !Number.isInteger(boundRunTabId)
    ) {
      closedPendingBind = true;
    }
  }
  // Storage names this tab as the run's proposed tab, whether or not that
  // bind is still in flight or could still land: a restarted worker revokes
  // the run, so this one does too.
  if (
    storedProposedBinding &&
    storedProposedBinding.runId === boundRunId &&
    storedProposedBinding.tabId === tabId &&
    boundRunId !== revokedRunId
  ) {
    // Unless a write clearing that proposal is in flight: it decides (see
    // clearingProposal).
    if (clearingProposal && clearingProposal.runId === boundRunId && clearingProposal.tabId === tabId) {
      clearingProposal.closedDuringClear = true;
    } else {
      closedPendingBind = true;
    }
  }
  const deferred = Boolean(committingAway) && !closedPendingBind;
  if (deferred) committingAway.oldTabClosed = true;
  // The run's own tab closed, even while sync is down or the worker restarted,
  // or a tab it was being bound to closed: the whole run is revoked, including
  // any other tab it already has, and keeps no tab until a new run ID starts.
  if (Number.isInteger(tabId) && ((boundRunTabId === tabId && !deferred) || closedPendingBind)) {
    if (boundRunId) {
      revokeRun(boundRunId, tabId);
    } else {
      boundRunTabId = null;
      void persistRunSnapshot();
    }
  }
  if (lastRunTabId === tabId) setLastRun(lastRunId, null, false);
  if (recordingTabId === tabId) {
    recordingTabId = null;
    recordingEpoch += 1;
  }
  // An unrelated tab changes no stored state, so it writes none: a snapshot
  // taken while a run change is being written would store the state before it.
  const entry = trackedPopups.get(tabId);
  if (trackedPopups.delete(tabId)) void persistRunSnapshot();
  pruneOrphanedPopups();
  return entry;
}

async function handleClosedChildWindow(windowId) {
  await ensureSessionHydrated();
  let returned = false;
  let removed = false;
  for (const [childTabId, entry] of Array.from(trackedPopups.entries())) {
    if (entry.childWindowId === windowId) {
      trackedPopups.delete(childTabId);
      removed = true;
      if (await focusParentTab(entry)) returned = true;
    }
  }
  if (removed) void persistRunSnapshot();
  pruneOrphanedPopups();
  return returned;
}

function handleWindowFocusChanged(windowId) {
  if (!Number.isInteger(windowId)) return;
  let changed = false;
  for (const entry of trackedPopups.values()) {
    const nextFocused = entry.childWindowId === windowId;
    if (entry.focused !== nextFocused) {
      entry.focused = nextFocused;
      changed = true;
    }
  }
  if (changed) persistRunSnapshot();
}

const authPauseAckPromises = new WeakMap();

async function recordAuthInterstitial(msg, sender) {
  await ensureSessionHydrated();
  const tabId = sender && sender.tab && Number.isInteger(sender.tab.id) ? sender.tab.id : null;
  if (!Number.isInteger(tabId)) {
    return { ok: false, error: 'auth_sender_missing_tab' };
  }
  // Ignore subframe/ad-iframe detections: only top-level frame auth walls pause a run.
  if (Number.isInteger(sender.frameId) && sender.frameId !== 0) {
    return { ok: true, ignored: true, reason: 'subframe_ignored' };
  }
  // Pause on the active run tab, the recording's tab, or a tracked SSO/child popup tab.
  if (!isCaptureTab(tabId)) {
    return { ok: true, ignored: true, reason: 'no_active_run_on_tab' };
  }

  const kind = VALID_AUTH_KINDS.has(msg && msg.kind) ? msg.kind : 'signin';
  const rawSignals = Array.isArray(msg && msg.signals) ? msg.signals : [];
  const signals = rawSignals
    .filter((s) => typeof s === 'string' && /^[a-z0-9_]{1,32}$/.test(s))
    .slice(0, 8);
  const origin = sender && typeof sender.origin === 'string' ? sender.origin : '';

  // Zero credential storage: strictly structural metadata only, keyed by tabId.
  // Set local pause state BEFORE awaiting native-host ack so no network POST or
  // DOM evidence slips through during the native-host round-trip.
  const entry = {
    paused: true,
    kind,
    tabId,
    origin,
    signals,
    detectedAt: Date.now(),
    hostAcked: false,
    mode: 'capture_paused_local',
  };
  authPauseByTab.set(tabId, entry);
  persistSession(SESSION_AUTH_KEY, serializeAuthPauses());
  setBadge(recording);

  // Pause browser evidence & network capture immediately on this tab.
  notifyTabAuthPaused(tabId, true);
  for (const [reqId, pending] of Array.from(pendingSaves.entries())) {
    if (pending && pending.tabId === tabId) pendingSaves.delete(reqId);
  }

  // Notify local native host of the structural auth pause.
  const hostAckPromise = (async () => {
    let hostAcked = false;
    try {
      const reply = await sendCopilotNative({
        type: 'COPILOT_AUTH_PAUSED',
        tab_id: tabId,
        kind,
        signals,
        origin,
      });
      hostAcked = Boolean(
        reply && reply.ok === true && reply.type === 'COPILOT_AUTH_PAUSED_ACK'
      );
    } catch (e) {
      hostAcked = false;
    }

    // Update entry even if resumeAfterAuth is awaiting this promise.
    if (authPauseByTab.get(tabId) === entry) {
      entry.hostAcked = hostAcked;
      entry.mode = hostAcked ? 'capture_paused_host_acked' : 'capture_paused_local';
      persistSession(SESSION_AUTH_KEY, serializeAuthPauses());
      setBadge(recording);
    }
    return hostAcked;
  })();
  authPauseAckPromises.set(entry, hostAckPromise);
  await hostAckPromise;
  return entry;
}

async function resumeAfterAuth(tabId) {
  await ensureSessionHydrated();
  const entry = getActiveAuthPause(tabId);
  if (!entry) {
    return { ok: true, resumed: false };
  }
  // Wait for any in-flight COPILOT_AUTH_PAUSED round-trip so resume never
  // races ahead of a cold-starting native host and leaves it stuck paused.
  const pendingAck = authPauseAckPromises.get(entry);
  if (pendingAck) {
    try {
      await pendingAck;
    } catch (e) {}
  }
  // Guard against a newer pause replacing this entry while awaiting ack.
  if (authPauseByTab.get(entry.tabId) !== entry) {
    return {
      ok: true,
      resumed: false,
      stale: true,
      tabId: entry.tabId,
    };
  }
  // If the native host acknowledged the pause, require an explicit matched
  // COPILOT_AUTH_RESUMED_ACK (ok:true) before clearing the pause state.
  if (entry.hostAcked) {
    let reply = null;
    try {
      reply = await sendCopilotNative({
        type: 'COPILOT_AUTH_RESUMED',
        tab_id: entry.tabId,
        kind: entry.kind,
      });
    } catch (e) {
      reply = { ok: false, error: 'native_host_error' };
    }
    if (!reply || reply.ok !== true || reply.type !== 'COPILOT_AUTH_RESUMED_ACK') {
      return {
        ok: false,
        resumed: false,
        error: (reply && reply.error) || 'native_host_rejected',
      };
    }
  }
  // Re-check after awaiting the native host so a stale Resume never wipes a
  // newer MFA pause on the same tab.
  if (authPauseByTab.get(entry.tabId) !== entry) {
    return {
      ok: true,
      resumed: false,
      stale: true,
      tabId: entry.tabId,
    };
  }
  authPauseByTab.delete(entry.tabId);
  persistSession(SESSION_AUTH_KEY, serializeAuthPauses());
  notifyTabAuthPaused(entry.tabId, false);
  setBadge(recording);
  return {
    ok: true,
    resumed: true,
    tabId: entry.tabId,
    hostAcked: Boolean(entry.hostAcked),
  };
}

if (typeof chrome !== 'undefined') {
  void ensureSessionHydrated();
  try {
    if (chrome.tabs && chrome.tabs.onCreated && typeof chrome.tabs.onCreated.addListener === 'function') {
      chrome.tabs.onCreated.addListener((tab) => {
        handleOpenedTab(tab);
        retryStaleSession();
      });
    }
    if (chrome.tabs && chrome.tabs.onUpdated && typeof chrome.tabs.onUpdated.addListener === 'function') {
      chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
        handleTabUpdated(tabId, changeInfo, tab);
        // Keep sign-in/MFA pause active across password -> MFA redirects until
        // the operator explicitly clicks Resume (COPILOT_RESUME_AUTH) or closes
        // the tab; re-notify the new document once navigation completes.
        if (changeInfo && changeInfo.status === 'complete' && isTabAuthPaused(tabId)) {
          notifyTabAuthPaused(tabId, true);
        }
        retryStaleSession();
      });
    }
    if (chrome.tabs && chrome.tabs.onRemoved && typeof chrome.tabs.onRemoved.addListener === 'function') {
      chrome.tabs.onRemoved.addListener((tabId) => {
        void handleClosedChildTab(tabId).then(retryStaleSession, retryStaleSession);
      });
    }
    if (chrome.windows && chrome.windows.onRemoved && typeof chrome.windows.onRemoved.addListener === 'function') {
      chrome.windows.onRemoved.addListener((windowId) => {
        void handleClosedChildWindow(windowId).then(retryStaleSession, retryStaleSession);
      });
    }
    if (chrome.windows && chrome.windows.onFocusChanged && typeof chrome.windows.onFocusChanged.addListener === 'function') {
      chrome.windows.onFocusChanged.addListener(handleWindowFocusChanged);
    }
  } catch (e) {}
}

const scheduleTimer = typeof setTimeout === 'function' ? setTimeout : null;
const cancelTimer = typeof clearTimeout === 'function' ? clearTimeout : null;

if (
  typeof chrome !== 'undefined' &&
  chrome.runtime &&
  chrome.runtime.onInstalled &&
  typeof chrome.runtime.onInstalled.addListener === 'function'
) {
  try {
    chrome.runtime.onInstalled.addListener((details) => {
      if (details && details.reason === 'install') {
        try {
          chrome.action.setTitle({
            title: 'OpenAdapt Co-Pilot — click to open Getting Started',
          });
        } catch (e) {}
      }
    });
  } catch (e) {}
}

if (
  typeof chrome !== 'undefined' &&
  chrome.sidePanel &&
  typeof chrome.sidePanel.setPanelBehavior === 'function'
) {
  try {
    const maybePromise = chrome.sidePanel.setPanelBehavior({
      openPanelOnActionClick: true,
    });
    if (maybePromise && typeof maybePromise.catch === 'function') {
      maybePromise.catch(() => {});
    }
  } catch (e) {}
}

function setBadge(active) {
  let text = '';
  let color = '#00000000';
  let title = 'OpenAdapt extension evidence (idle)';
  if (active) {
    text = 'REC';
    color = '#b00020';
    title = 'OpenAdapt Co-Pilot (recording)';
  } else if (getActiveAuthPause()) {
    text = 'AUTH';
    color = '#7c3aed';
    title = 'OpenAdapt Co-Pilot (sign-in / MFA pause)';
  } else if (copilotHaltCount > 0) {
    text = 'HALT';
    color = '#d97706';
    title = 'OpenAdapt Co-Pilot (action needed)';
  }
  try {
    chrome.action.setBadgeText({ text });
    chrome.action.setBadgeBackgroundColor({ color });
    chrome.action.setTitle({ title });
  } catch (e) {}
}

function ensurePort() {
  if (port) return port;
  try {
    port = chrome.runtime.connectNative(NATIVE_HOST);
    port.onDisconnect.addListener(() => {
      port = null;
    });
  } catch (e) {
    port = null;
  }
  return port;
}

function failCopilotQueue(errorMessage) {
  const pending = Array.from(copilotPending.values());
  copilotPending.clear();
  for (const entry of pending) {
    if (entry.timer && cancelTimer) cancelTimer(entry.timer);
    entry.resolve({ ok: false, error: errorMessage });
  }
}

function ensureCopilotPort() {
  if (copilotPort) return copilotPort;
  if (!chrome.runtime || typeof chrome.runtime.connectNative !== 'function') {
    return null;
  }
  try {
    const p = chrome.runtime.connectNative(NATIVE_HOST);
    p.onMessage.addListener((reply) => {
      if (!reply || typeof reply !== 'object') return;
      if (typeof reply.request_id === 'string' && reply.request_id) {
        const matched = copilotPending.get(reply.request_id);
        if (!matched) {
          // Late or unsolicited reply for a timed-out/unknown request_id: drop it.
          return;
        }
        copilotPending.delete(reply.request_id);
        if (matched.timer && cancelTimer) cancelTimer(matched.timer);
        matched.resolve(reply);
        return;
      }
      // Fallback for legacy/mock hosts that omit request_id: only match by exact
      // expected reply type so a late COPILOT_STATE can never resolve resumeAfterAuth.
      if (typeof reply.type === 'string' && reply.type) {
        for (const [reqId, entry] of copilotPending.entries()) {
          if (entry.expectedType === reply.type) {
            copilotPending.delete(reqId);
            if (entry.timer && cancelTimer) cancelTimer(entry.timer);
            entry.resolve(reply);
            return;
          }
        }
      }
    });
    p.onDisconnect.addListener(() => {
      const err =
        chrome.runtime && chrome.runtime.lastError && chrome.runtime.lastError.message
          ? chrome.runtime.lastError.message
          : 'native_host_disconnected';
      if (copilotPort === p) {
        copilotPort = null;
      }
      failCopilotQueue(err);
    });
    copilotPort = p;
    return p;
  } catch (e) {
    copilotPort = null;
    return null;
  }
}

function sendCopilotNative(payload) {
  return new Promise((resolve) => {
    const p = ensureCopilotPort();
    if (!p) {
      resolve({ ok: false, error: 'native_host_unavailable' });
      return;
    }
    const requestId = `req_${nextCopilotRequestId++}`;
    const expectedType =
      payload && typeof payload.type === 'string'
        ? EXPECTED_REPLY_TYPES[payload.type] || null
        : null;
    const entry = { resolve, timer: null, expectedType };
    if (scheduleTimer) {
      entry.timer = scheduleTimer(() => {
        if (copilotPending.delete(requestId)) {
          resolve({ ok: false, error: 'native_host_timeout' });
        }
      }, 5000);
    }
    copilotPending.set(requestId, entry);
    try {
      p.postMessage(Object.assign({}, payload, { request_id: requestId }));
    } catch (e) {
      copilotPending.delete(requestId);
      if (entry.timer && cancelTimer) cancelTimer(entry.timer);
      copilotPort = null;
      resolve({
        ok: false,
        error: String((e && e.message) || e || 'native_post_failed'),
      });
    }
  });
}

function collectCopilotHighlights(state) {
  if (!state || typeof state !== 'object') return [];
  const list = [];
  const seen = new Set();
  for (const item of Array.isArray(state.field_highlights) ? state.field_highlights : []) {
    if (!item || typeof item !== 'object' || !item.dom_selector) continue;
    list.push({
      dom_selector: String(item.dom_selector),
      badge_state: String(item.badge_state || 'halt'),
      caption: String(item.caption || ''),
    });
    seen.add(String(item.dom_selector));
  }
  for (const halt of Array.isArray(state.halts) ? state.halts : []) {
    if (!halt || typeof halt !== 'object' || !halt.dom_selector) continue;
    const selector = String(halt.dom_selector);
    if (seen.has(selector)) continue;
    const isConflict =
      halt.kind === 'prefill_entity_conflict' || halt.kind === 'prefill_value_conflict';
    list.push({
      dom_selector: selector,
      badge_state: isConflict ? 'conflict' : 'halt',
      caption: String(halt.message || halt.field_label || ''),
    });
    seen.add(selector);
  }
  return list;
}

// Only a tab Chrome confirms is on an http(s) page: a tab with no URL may be
// any page, and content.js runs on http(s) pages only.
function isHighlightableTab(tab) {
  if (!tab || !Number.isInteger(tab.id)) return false;
  return Boolean(extractHostname(tab.url));
}

function extractHostname(rawUrl) {
  if (typeof rawUrl !== 'string' || !rawUrl) return null;
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.hostname || null;
    }
  } catch (e) {}
  return null;
}

// The active http(s) tab of `windowId` (the side panel's own window). Without
// a window, or when that window's active tab is not a confirmed web page, there
// is no tab: another window's tab is never used.
function queryActiveWebTab(windowId) {
  const none = { tabId: null, hostname: null, isWebPage: false };
  if (!Number.isInteger(windowId)) return Promise.resolve(none);
  return new Promise((resolve) => {
    try {
      chrome.tabs.query({ active: true, windowId }, (tabs) => {
        void (chrome.runtime && chrome.runtime.lastError);
        const webTab = (Array.isArray(tabs) ? tabs : []).find(
          (t) => t && t.windowId === windowId && isHighlightableTab(t)
        );
        resolve(
          webTab
            ? { tabId: webTab.id, hostname: extractHostname(webTab.url), isWebPage: true }
            : none
        );
      });
    } catch (e) {
      resolve(none);
    }
  });
}

async function inspectActiveWebTab(explicitTabId, windowId) {
  let targetTabId = Number.isInteger(explicitTabId) ? explicitTabId : null;
  let hostname = null;
  if (!Number.isInteger(targetTabId)) {
    const active = await queryActiveWebTab(windowId);
    if (!active || !active.isWebPage || !Number.isInteger(active.tabId)) {
      return { ok: false, error: 'no_web_page' };
    }
    targetTabId = active.tabId;
    hostname = active.hostname;
  }
  return new Promise((resolve) => {
    let settled = false;
    const finish = (result) => {
      if (settled) return;
      settled = true;
      resolve(result);
    };
    const guard = scheduleTimer
      ? scheduleTimer(() => finish({ ok: false, error: 'inspect_timeout' }), 2000)
      : null;
    try {
      const cb = (resp) => {
        if (guard && cancelTimer) cancelTimer(guard);
        const lastErr =
          chrome.runtime && chrome.runtime.lastError
            ? chrome.runtime.lastError.message
            : null;
        if (lastErr || !resp || !resp.ok || !resp.inspection) {
          finish({ ok: false, error: 'page_not_inspectable', hostname });
          return;
        }
        const inspection = Object.assign({}, resp.inspection);
        if (!inspection.hostname && hostname) {
          inspection.hostname = hostname;
        }
        finish({ ok: true, inspection });
      };
      // Prefer frameId 0 when the runtime supports options; fall back cleanly in tests.
      try {
        chrome.tabs.sendMessage(
          targetTabId,
          { type: 'COPILOT_INSPECT_PAGE' },
          { frameId: 0 },
          cb
        );
      } catch (e) {
        chrome.tabs.sendMessage(targetTabId, { type: 'COPILOT_INSPECT_PAGE' }, cb);
      }
    } catch (e) {
      if (guard && cancelTimer) cancelTimer(guard);
      finish({ ok: false, error: 'page_not_inspectable', hostname });
    }
  });
}

function broadcastCopilotHighlights(highlights, forceScroll, runId) {
  lastCopilotHighlights = Array.isArray(highlights) ? highlights.slice() : [];
  lastCopilotHighlightsRunId = typeof runId === 'string' && runId ? runId : null;
  return new Promise((resolve) => {
    try {
      chrome.tabs.query({}, (tabs) => {
        // Run tabs get the highlights. Every other tab gets an empty list,
        // which only clears captions left from an earlier run or a tab that
        // has left the run; it carries no workflow details.
        const targets = (tabs || []).filter(isHighlightableTab);
        if (!targets.length) {
          resolve();
          return;
        }
        let pending = targets.length;
        let settled = false;
        const finish = () => {
          if (settled) return;
          settled = true;
          resolve();
        };
        const guard = scheduleTimer ? scheduleTimer(finish, 400) : null;
        const onOneDone = () => {
          void (chrome.runtime && chrome.runtime.lastError);
          pending -= 1;
          if (pending <= 0) {
            if (guard && cancelTimer) cancelTimer(guard);
            finish();
          }
        };
        for (const tab of targets) {
          try {
            chrome.tabs.sendMessage(
              tab.id,
              {
                type: 'COPILOT_APPLY_HIGHLIGHTS',
                highlights: highlightsForTab(tab.id),
                forceScroll: Boolean(forceScroll),
              },
              onOneDone
            );
          } catch (e) {
            onOneDone();
          }
        }
      });
    } catch (e) {
      resolve();
    }
  });
}

// Frame identity comes from Chrome (MessageSender), not from the page: a
// content script cannot spoof which tab/frame/origin it runs in. Any
// page-supplied `frame` block is replaced. sender.url is not copied (it can
// carry query tokens); the content script sends a stripped frame_url.
function stampSender(evidence, sender) {
  const out = Object.assign({}, evidence);
  delete out.frame;
  if (!sender || typeof sender !== 'object') return out;
  const frame = {};
  if (sender.tab && Number.isInteger(sender.tab.id)) frame.tab_id = sender.tab.id;
  if (Number.isInteger(sender.frameId)) frame.frame_id = sender.frameId;
  if (typeof sender.documentId === 'string') frame.document_id = sender.documentId;
  if (typeof sender.origin === 'string') frame.origin = sender.origin;
  if (Object.keys(frame).length) out.frame = frame;
  return out;
}

function deliver(evidence) {
  if (!recording) return;
  const p = ensurePort();
  if (!p) {
    // Native host missing: keep a short in-memory queue for tests / attach later.
    if (queued.length < 1000) queued.push(evidence);
    return;
  }
  try {
    p.postMessage({ type: 'EXTENSION_EVIDENCE', schema: SCHEMA, evidence });
  } catch (e) {
    if (queued.length < 1000) queued.push(evidence);
  }
}

function sendRecordingToTab(tabId, active) {
  if (!Number.isInteger(tabId)) return;
  try {
    chrome.tabs.sendMessage(tabId, { type: 'SET_RECORDING', active }, () => {
      void (chrome.runtime && chrome.runtime.lastError);
    });
  } catch (e) {}
}

// Start only goes to the tabs in capture scope, so other tabs never attach
// their input listeners. Stop goes to every tab.
function broadcastRecording(active) {
  if (active) {
    const tabs = new Set([recordingTabId, activeRunTabId, ...trackedPopups.keys()]);
    for (const tabId of tabs) {
      if (isCaptureTab(tabId)) sendRecordingToTab(tabId, true);
    }
    return;
  }
  chrome.tabs.query({}, (tabs) => {
    for (const tab of tabs || []) {
      if (!tab.id) continue;
      sendRecordingToTab(tab.id, false);
    }
  });
}

function clearTrackedPopupsIfIdle() {
  if (hasActiveRun() || trackedPopups.size === 0) return;
  let cleared = false;
  for (const childTabId of Array.from(trackedPopups.keys())) {
    if (isUnconfirmedRunPopup(childTabId)) continue;
    trackedPopups.delete(childTabId);
    cleared = true;
  }
  if (cleared) persistRunSnapshot();
}

function bindRecordingTab(tabId) {
  const prev = recordingTabId;
  recordingTabId = Number.isInteger(tabId) ? tabId : null;
  recordingEpoch += 1;
  if (prev !== recordingTabId) pruneOrphanedPopups();
  if (Number.isInteger(prev) && prev !== recordingTabId && !isCaptureTab(prev)) {
    sendRecordingToTab(prev, false);
  }
  broadcastRecording(true);
  return recordingTabId;
}

// The tab a side-panel Start records: the active tab of the side panel's own
// window, and only if it shows an http(s) page. Never another window's tab,
// and never a chrome:// or blank tab that could navigate to a site later.
function queryRecordingTab(windowId) {
  const query = Number.isInteger(windowId)
    ? { active: true, windowId }
    : { active: true, lastFocusedWindow: true };
  return new Promise((resolve) => {
    try {
      chrome.tabs.query(query, (tabs) => {
        void (chrome.runtime && chrome.runtime.lastError);
        const list = Array.isArray(tabs) ? tabs : [];
        const tab = list.find(
          (t) =>
            t &&
            Number.isInteger(t.id) &&
            (!Number.isInteger(windowId) || t.windowId === windowId) &&
            extractHostname(t.url)
        );
        resolve(tab ? tab.id : null);
      });
    } catch (e) {
      resolve(null);
    }
  });
}

let recordingStartGeneration = 0;

function stopRecording() {
  recordingStartGeneration += 1;
  recordingEpoch += 1;
  recording = false;
  recordingTabId = null;
  recordingToken = null;
  setBadge(false);
  broadcastRecording(false);
  queued = [];
  pendingSaves.clear();
  pruneOrphanedPopups();
  clearTrackedPopupsIfIdle();
}

function startRecordingOn(tabId) {
  // A Start while recording rebinds the same recording; a fresh one gets a
  // new token, so no popup from before it counts as its own.
  if (!recording || !recordingToken) {
    recordingSessionCount += 1;
    recordingToken = `${workerToken}:${recordingSessionCount}`;
  }
  recording = true;
  setBadge(true);
  return bindRecordingTab(tabId);
}

// Start or stop a recording. Starting binds it to `tabId` when given, or else
// to the active http(s) tab of `windowId` (the side panel's window). When no
// such tab exists, recording stays off and the promise resolves to null.
function setRecording(active, tabId, windowId) {
  if (!active) {
    stopRecording();
    return Promise.resolve(null);
  }
  if (Number.isInteger(tabId)) {
    if (sessionHydrated) return Promise.resolve(startRecordingOn(tabId));
    const generation = ++recordingStartGeneration;
    return ensureSessionHydrated().then((hydrated) => {
      if (generation !== recordingStartGeneration) return recording ? recordingTabId : null;
      return hydrated ? startRecordingOn(tabId) : null;
    });
  }
  return startRecordingInWindow(windowId).then((r) =>
    r.superseded ? (recording ? recordingTabId : null) : r.tabId
  );
}

// A side-panel Start: resolves to { superseded, tabId }. A Stop or another
// Start that arrived while the query ran wins, and this Start bound nothing.
// Recording starts only once session state, including persisted sign-in
// pauses, has loaded: until then a paused tab looks unpaused.
async function startRecordingInWindow(windowId) {
  const generation = ++recordingStartGeneration;
  const hydrated = await ensureSessionHydrated();
  if (generation !== recordingStartGeneration) return { superseded: true, tabId: null };
  if (!hydrated) return { superseded: false, tabId: null, error: 'session_not_loaded' };
  const found = await queryRecordingTab(windowId);
  if (generation !== recordingStartGeneration) return { superseded: true, tabId: null };
  if (!Number.isInteger(found)) return { superseded: false, tabId: null };
  return { superseded: false, tabId: startRecordingOn(found) };
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || typeof msg !== 'object') return;
  // A poll retries the stored state itself, after it hydrates and waits for
  // any commit in flight.
  if (msg.type !== 'COPILOT_SYNC_STATE') retryStaleSession();
  if (msg.type === 'GET_RECORDING') {
    const isSidePanel =
      sender &&
      !sender.tab &&
      sender.url === chrome.runtime.getURL('sidepanel.html');
    if (!isSidePanel) {
      sendResponse({ ok: false, error: 'recording_requires_sidepanel' });
      return true;
    }
    sendResponse({ ok: true, active: recording });
    return true;
  }
  if (msg.type === 'SET_RECORDING') {
    const isSidePanel =
      sender &&
      !sender.tab &&
      sender.url === chrome.runtime.getURL('sidepanel.html');
    if (!isSidePanel) {
      sendResponse({ ok: false, error: 'recording_requires_sidepanel' });
      return true;
    }
    const windowId = Number.isInteger(msg.windowId) ? msg.windowId : undefined;
    // Start records only in the side panel's own window; without its ID there
    // is no window to record, so Start is refused rather than guessed.
    if (msg.active && windowId === undefined) {
      sendResponse({ ok: false, active: recording, tabId: null, error: 'recording_needs_window' });
      return true;
    }
    if (!msg.active) {
      stopRecording();
      sendResponse({ ok: true, active: recording, tabId: null });
      return true;
    }
    startRecordingInWindow(windowId).then(({ superseded, tabId, error }) => {
      // A later Start or a Stop replaced this one; never report another
      // window's recording tab as this Start's.
      if (superseded) {
        sendResponse({ ok: false, error: 'superseded', active: recording, tabId: null });
        return;
      }
      if (error) {
        sendResponse({ ok: false, error, active: recording, tabId: null });
        return;
      }
      // Start bound no tab in this window. Another window's recording may
      // still run (`active`), but this Start did not succeed.
      if (!recording || !Number.isInteger(tabId)) {
        sendResponse({
          ok: false,
          active: recording,
          tabId: null,
          error: 'recording_needs_web_page',
        });
        return;
      }
      sendResponse({ ok: true, active: recording, tabId });
    });
    return true;
  }
  if (msg.type === 'CONTENT_READY') {
    const readyTabId = sender && sender.tab && Number.isInteger(sender.tab.id) ? sender.tab.id : null;
    if (pendingPopups.has(readyTabId) && !(sender && sender.frameId)) {
      const reply = () => handleContentReady(sender, sendResponse);
      void admitPendingPopup(readyTabId, msg).then(reply, reply);
      return true;
    }
    handleContentReady(sender, sendResponse);
    return true;
  }
  if (msg.type === 'EXTENSION_EVIDENCE') {
    const senderTabId = sender && sender.tab && Number.isInteger(sender.tab.id) ? sender.tab.id : null;
    // Persisted sign-in pauses are unknown until session state loads.
    if (!sessionHydrated) {
      void ensureSessionHydrated();
      sendResponse({ ok: true, active: false });
      return true;
    }
    if (isTabAuthPaused(senderTabId)) {
      sendResponse({ ok: true, active: recording, paused: true });
      return true;
    }
    const inScope = isCaptureTab(senderTabId);
    if (recording && inScope && msg.evidence) deliver(stampSender(msg.evidence, sender));
    sendResponse({ ok: true, active: recording && inScope });
    return true;
  }
  if (msg.type === 'GET_STATE') {
    sendResponse({ active: recording, queued: queued.length });
    return true;
  }
  if (msg.type === 'AUTH_INTERSTITIAL_DETECTED') {
    (async () => {
      const pause = await recordAuthInterstitial(msg, sender);
      if (pause && pause.ok === false) {
        sendResponse(pause);
        return;
      }
      if (pause && pause.ignored) {
        sendResponse(pause);
        return;
      }
      sendResponse({ ok: true, authPause: pause });
    })();
    return true;
  }
  const sidePanelOnlyTypes = new Set([
    'COPILOT_SYNC_STATE',
    'COPILOT_DECISION',
    'COPILOT_GET_POPUP_STATE',
    'COPILOT_RETURN_TO_PARENT',
    'COPILOT_GET_AUTH_STATE',
    'COPILOT_AUTH_RESUME',
    'COPILOT_GET_ACTIVE_TAB',
    'COPILOT_INSPECT_PAGE',
  ]);
  if (
    sidePanelOnlyTypes.has(msg.type) &&
    sender.url !== chrome.runtime.getURL('sidepanel.html')
  ) {
    sendResponse({ ok: false, error: 'copilot_requires_sidepanel' });
    return true;
  }
  if (msg.type === 'COPILOT_GET_ACTIVE_TAB') {
    (async () => {
      const info = await queryActiveWebTab(
        Number.isInteger(msg.windowId) ? msg.windowId : undefined
      );
      sendResponse({ ok: true, ...info });
    })();
    return true;
  }
  if (msg.type === 'COPILOT_INSPECT_PAGE') {
    (async () => {
      const res = await inspectActiveWebTab(
        Number.isInteger(msg.tabId) ? msg.tabId : undefined,
        Number.isInteger(msg.windowId) ? msg.windowId : undefined
      );
      sendResponse(res);
    })();
    return true;
  }
  if (msg.type === 'COPILOT_GET_POPUP_STATE') {
    sendResponse({ ok: true, popup: getActivePopupSummary(), popups: serializePopups() });
    return true;
  }
  if (msg.type === 'COPILOT_RETURN_TO_PARENT') {
    (async () => {
      const target =
        Number.isInteger(msg.childTabId) && trackedPopups.has(msg.childTabId)
          ? trackedPopups.get(msg.childTabId)
          : getActivePopupSummary();
      const returned = target ? await focusParentTab(target) : false;
      sendResponse({ ok: returned, popup: target });
    })();
    return true;
  }
  if (msg.type === 'COPILOT_GET_AUTH_STATE') {
    const targetTabId = Number.isInteger(msg.tabId) ? msg.tabId : undefined;
    sendResponse({
      ok: true,
      authPause: getActiveAuthPause(targetTabId),
      authPauses: serializeAuthPauses(),
    });
    return true;
  }
  if (msg.type === 'COPILOT_AUTH_RESUME') {
    (async () => {
      const targetTabId = Number.isInteger(msg.tabId) ? msg.tabId : undefined;
      const res = await resumeAfterAuth(targetTabId);
      sendResponse(res);
    })();
    return true;
  }
  if (msg.type === 'COPILOT_SYNC_STATE') {
    (async () => {
      const mySeq = ++copilotSyncSeq;
      // A newer poll, or a revocation, started while this one awaited: it
      // reports nothing, and changes neither the run nor its captions.
      const superseded = (state) =>
        sendResponse({
          ok: true,
          superseded: true,
          type: 'COPILOT_STATE',
          state: state || null,
          popupState: getActivePopupSummary(),
          authPause: getActiveAuthPause(),
        });
      const hydrated = await ensureSessionHydrated();
      if (mySeq !== copilotSyncSeq) return superseded(null);
      // A run change or rebind being committed lands or fails first: this
      // poll decides from the state storage then holds.
      while (runCommitSettled) await runCommitSettled;
      if (mySeq !== copilotSyncSeq) return superseded(null);
      // Run state left unstored by a failed or overwritten write is stored
      // again first, whole.
      if (hydrated) {
        await retrySessionPersist();
        if (mySeq !== copilotSyncSeq) return superseded(null);
      }
      const reply = await sendCopilotNative({ type: 'COPILOT_GET_STATE' });
      if (mySeq !== copilotSyncSeq) return superseded(reply && reply.ok ? reply.state : null);
      if (!reply || !reply.ok) {
        copilotRunActive = false;
        // A failed poll ends nothing: a live run's tab stays unconfirmed (so
        // its live captions are never replayed as final), and a finish the
        // host already confirmed keeps its final captions on its tab.
        // A recording has its own tab; the former run tab leaves capture scope.
        if (Number.isInteger(activeRunTabId)) {
          setActiveRunTab(null);
        }
        clearTrackedPopupsIfIdle();
        sendResponse({
          ok: false,
          error: (reply && reply.error) || 'copilot_sync_failed',
          state: null,
          popupState: getActivePopupSummary(),
          authPause: getActiveAuthPause(),
        });
        return;
      }
      const state = reply.state || null;
      copilotRunId =
        state && typeof state.run_id === 'string' && state.run_id ? state.run_id : null;
      copilotRunActive = isActiveRunState(state);
      // Final captions stay only on the tab bound for this same run ID. A new
      // run, even one whose predecessor's end this panel never saw, inherits
      // no tab: the old tab gets an empty list below, clearing its captions.
      if (copilotRunId !== lastRunId) setLastRun(lastRunId, null, false);
      // The host's run is known: restored popups of the stored run are now
      // either confirmed with its tab below or retired with it.
      if (hydrated) runStatePolled = true;
      if (copilotRunActive) {
        const explicitTabId = Number.isInteger(msg.tabId) ? msg.tabId : undefined;
        const windowId = Number.isInteger(msg.windowId) ? msg.windowId : undefined;
        // A live run's tab shows final captions only once the run finishes.
        setLastRun(lastRunId, lastRunTabId, false);
        if (hydrated) {
          // The run change, if any, starts synchronously; a later one (a newer
          // poll binding another run) supersedes this poll.
          const binding = resolveAndSetActiveRunTab(
            explicitTabId,
            windowId,
            state.run_id,
            mySeq
          );
          const syncGen = runChangeGeneration;
          await binding;
          if (
            mySeq !== copilotSyncSeq ||
            syncGen !== runChangeGeneration ||
            copilotRunId !== state.run_id
          ) {
            // Superseded during the tab lookup: this poll's captions may be
            // older than the current run's, so it neither caches nor sends
            // them.
            return superseded(state);
          }
        } else if (Number.isInteger(activeRunTabId)) {
          // Stored state unknown: the run may be revoked or bound elsewhere.
          setActiveRunTab(null);
        }
      } else {
        // A terminal run (aborted, verified, refuted...) keeps no tab or popups.
        // Its final captions stay on the tab bound for this same run, unless
        // the run was revoked: then no tab shows them.
        if (copilotRunId && copilotRunId === revokedRunId) {
          setLastRun(null, null, false);
        } else {
          setLastRun(
            lastRunId,
            lastRunTabId,
            Boolean(copilotRunId && copilotRunId === lastRunId)
          );
        }
        if (Number.isInteger(activeRunTabId)) setActiveRunTab(null);
        setBoundRun(null, null);
        pruneOrphanedPopups();
      }
      clearTrackedPopupsIfIdle();
      copilotHaltCount =
        state && Array.isArray(state.halts) ? state.halts.length : 0;
      setBadge(recording);
      // A revoked run's captions are neither cached nor sent.
      const highlights =
        copilotRunId && copilotRunId === revokedRunId ? [] : collectCopilotHighlights(state);
      await broadcastCopilotHighlights(highlights, Boolean(msg.forceScroll), copilotRunId);
      // A newer poll finished while the tabs acknowledged these captions: its
      // state, not this one, is the current one.
      if (mySeq !== copilotSyncSeq) return superseded(state);
      sendResponse({
        ok: true,
        type: 'COPILOT_STATE',
        state,
        // A live run with no web tab in the side panel's window stays unbound.
        // A revoked run (its tab closed) never rebinds, so it is not reported.
        runTabUnbound:
          hydrated &&
          copilotRunActive &&
          !Number.isInteger(activeRunTabId) &&
          !(copilotRunId && copilotRunId === revokedRunId),
        popupState: getActivePopupSummary(),
        authPause: getActiveAuthPause(),
      });
    })();
    return true;
  }
  if (msg.type === 'COPILOT_DECISION') {
    if (!msg.decision || typeof msg.decision !== 'object') {
      sendResponse({ ok: false, error: 'decision object required' });
      return true;
    }
    (async () => {
      const reply = await sendCopilotNative({
        type: 'COPILOT_SUBMIT_DECISION',
        decision: msg.decision,
        binding: msg.binding,
      });
      sendResponse(
        reply || { ok: false, error: 'copilot_decision_failed' }
      );
    })();
    return true;
  }
});

// --- Network saves (chrome.webRequest, observe only) -----------------------
// Only state-changing requests from tabs in capture scope (isCaptureTab), only
// while recording. Cookies are
// not requested (no 'extraHeaders'), and every record passes the fail-closed
// redactor before it is queued or sent. A record it cannot redact is dropped.
const SAVE_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);
const MAX_PENDING_SAVES = 200;
const pendingSaves = new Map();

function networkRedactor() {
  const r = globalThis.OpenAdaptNetworkRedact;
  return r && typeof r.redactNetworkSave === 'function' ? r : null;
}

function isTrackedSave(details) {
  if (!recording || !details || !sessionHydrated) return false;
  if (!SAVE_METHODS.has(String(details.method || '').toUpperCase())) return false;
  // tabId -1: the extension's own or browser-internal traffic.
  if (!Number.isInteger(details.tabId) || details.tabId < 0) return false;
  if (!isCaptureTab(details.tabId) && !pendingPopups.has(details.tabId)) return false;
  if (isTabAuthPaused(details.tabId)) return false;
  return true;
}

function onSaveRequest(details) {
  if (!isTrackedSave(details) || !networkRedactor()) return;
  if (pendingSaves.size >= MAX_PENDING_SAVES) return;
  pendingSaves.set(details.requestId, {
    method: details.method,
    url: details.url,
    type: details.type,
    tabId: details.tabId,
    frameId: details.frameId,
    timeStamp: details.timeStamp,
    requestBody: details.requestBody || null,
  });
}

function onSaveHeaders(details) {
  const pending = pendingSaves.get(details && details.requestId);
  if (pending) pending.requestHeaders = details.requestHeaders || [];
}

function onSaveCompleted(details) {
  const pending = pendingSaves.get(details && details.requestId);
  if (!pending) return;
  pendingSaves.delete(details.requestId);
  const redactor = networkRedactor();
  if (!recording || !sessionHydrated || !redactor) return;
  const held = pendingPopups.get(pending.tabId);
  if (!held && !isCaptureTab(pending.tabId)) return;
  if (isTabAuthPaused(pending.tabId)) return;
  const record = redactor.redactNetworkSave(
    Object.assign({}, pending, {
      statusCode: details.statusCode,
      responseHeaders: details.responseHeaders || [],
    })
  );
  if (!record) return;
  if (!held) deliver(record);
  else if (held.heldSaves.length < MAX_HELD_SAVES) held.heldSaves.push(record);
}

function onSaveFailed(details) {
  pendingSaves.delete(details && details.requestId);
}

function installNetworkListeners() {
  const wr = chrome.webRequest;
  if (!wr) return false;
  const filter = { urls: ['http://*/*', 'https://*/*'] };
  try {
    wr.onBeforeRequest.addListener(onSaveRequest, filter, ['requestBody']);
    wr.onBeforeSendHeaders.addListener(onSaveHeaders, filter, ['requestHeaders']);
    wr.onCompleted.addListener(onSaveCompleted, filter, ['responseHeaders']);
    wr.onErrorOccurred.addListener(onSaveFailed, filter);
  } catch (e) {
    return false;
  }
  return true;
}

const networkListening = installNetworkListeners();

// Expose for the Node harness.
if (typeof globalThis !== 'undefined') {
  globalThis.__openadaptExtensionBackground = {
    setRecording,
    setActiveRunTab,
    deliver,
    stampSender,
    trackOpenedChildTab,
    handleClosedChildTab,
    handleClosedChildWindow,
    handleWindowFocusChanged,
    recordAuthInterstitial,
    clearAuthStateForTab,
    resumeAfterAuth,
    getActivePopupSummary,
    getActiveAuthPause,
    get recording() {
      return recording;
    },
    get activeRunTabId() {
      return activeRunTabId;
    },
    get lastRunTabId() {
      return lastRunTabId;
    },
    get lastRunConfirmedTerminal() {
      return lastRunConfirmedTerminal;
    },
    get recordingTabId() {
      return recordingTabId;
    },
    get queued() {
      return queued.slice();
    },
    get networkListening() {
      return networkListening;
    },
    get pendingSaves() {
      return pendingSaves.size;
    },
    get copilotHaltCount() {
      return copilotHaltCount;
    },
    get authPauseState() {
      return getActiveAuthPause();
    },
    get authPauses() {
      return serializeAuthPauses();
    },
    get trackedPopups() {
      return serializePopups();
    },
    _reset() {
      recording = false;
      copilotRunActive = false;
      activeRunTabId = null;
      lastRunTabId = null;
      copilotRunId = null;
      lastRunId = null;
      lastRunConfirmedTerminal = false;
      boundRunId = null;
      boundRunTabId = null;
      revokedRunId = null;
      persistedRevokedRunId = null;
      pendingBinds.clear();
      runChangeGeneration += 1;
      copilotSyncSeq += 1;
      recordingTabId = null;
      recordingToken = null;
      queued = [];
      pendingSaves.clear();
      port = null;
      copilotHaltCount = 0;
      lastCopilotHighlights = [];
      lastCopilotHighlightsRunId = null;
      trackedPopups = new Map();
      pendingPopups.clear();
      tabsEvictedBeforeHydration.clear();
      sessionPersistDirty = false;
      sessionRetryQueued = false;
      sessionHydrateRetryNeeded = false;
      sessionWriteRetryNeeded = false;
      storedPopupIds = new Set();
      storedProposedBinding = null;
      clearingProposal = null;
      sessionWriteQueue = Promise.resolve();
      runCommitSettled = null;
      runTabDecisionSeq = 0;
      authPauseByTab = new Map();
      persistSession(SESSION_POPUPS_KEY, []);
      persistSession(SESSION_AUTH_KEY, []);
      persistSession(SESSION_REVOKED_RUN_KEY, null);
      persistSession(SESSION_BOUND_RUN_KEY, null);
      persistSession(SESSION_LAST_RUN_KEY, null);
      persistSession(SESSION_COMMITTED_RUN_KEY, null);
      if (copilotPort) {
        try {
          copilotPort.disconnect();
        } catch (e) {}
      }
      copilotPort = null;
      failCopilotQueue('reset');
      setBadge(false);
    },
  };
}

setBadge(false);
