"""Run an agent, then replay what it did with no agent and no YAML.

``auto_compile(agent, workflow_id=...)`` returns an ``AutoCompiler``. Its
``run(driver, params)`` does one of two things:

* **Run 1 (cold).** No program is cached for the workflow yet, so the agent
  does the task through a recording driver. Filling fields is never gated.
  The one save is held: ``on_before_commit(card)`` sees the staged values
  and may refuse, and then nothing is sent. The save is
  ``driver.submit(target)``, a step action of type ``submit``, or a
  ``driver.click(target)`` on a save control (see "Which clicks are saves"
  below). After the save the screen is read back and the record is reopened.
  When the reopened record holds every typed value in that value's own
  field, the screen shows each one and no new error text appeared, the
  run is ``VERIFIED`` and the trace is compiled into a program: the steps
  with each typed value replaced by the parameter it came from, the post-save
  check to repeat, and the parameters that name the record. The program is a
  JSON file under ``cache_dir`` that carries its own SHA-256. The trace ends
  at the save: a step the agent tries after it is refused and not run, and
  the run is not compiled. A trace is compiled only when Run 2 can't type
  Run 1's data or act on Run 1's record: a field listed in ``constants``
  keeps its typed value, every other typed value must equal exactly one
  parameter, every parameter must be typed somewhere unless it names the
  record (listed in ``key=``, or with an id-like name when ``key`` is not
  given) and is not empty, and no ``goto`` address or selector, the save
  selector included, may hold a parameter value (a value that names the
  record is also found where letters meet digits: ID ``7`` in ``#save7``).
  A parameter typed only into a field that a later fill overwrote is not
  typed anywhere; when no field keeps its value the save is refused before
  it is sent. A cold run writes the
  program only when no program is cached yet, so it never replaces one
  another worker published or repaired meanwhile.
* **Run 2..N (warm).** The program is replayed with the new parameters. The
  agent is never called (``agent_calls == 0``). Before anything is typed
  the program is checked again by the same rules, and a program file from
  an earlier version is refused, not replayed. Every field this run types a
  value into is checked, also one that was empty on Run 1, and a field this
  run clears must be empty in the reopened record.

Both runs claim ``(app, item key)`` in a work lease before touching the form
and send the save through ``BoundedSettleAndReconcile``, so two workers or a
retry cannot save the same record twice. The lease is ``lease=`` when given;
else a ``RemoteWorkLease`` when ``OPENADAPT_LEASE_URL`` is set (with
``OPENADAPT_API_KEY`` as its key and ``OPENADAPT_LEASE_HMAC_KEY`` to turn
item keys into digests before they leave), so workers on several machines
share one;
else a ``SharedWorkLease`` SQLite file under ``cache_dir``. The lease carries the
idempotency: the settle step does not reopen the record before saving
(``check_before_submit=False``), because a post-save screen can't show a
record absent before it exists. After the save the settle step reads the
screen back until the check passes or its budget runs out.

Every run returns an ``AutoRunResult`` with one word:

* ``VERIFIED``: the save was sent once and the post-save check passed.
* ``DUPLICATE_SKIPPED``: the lease says this record was already saved, so
  nothing was done.
* ``STOPPED``: anything else. A step whose field is gone, parameters that
  don't match the program, a refused save card, or a post-save check that
  didn't pass all stop the run instead of guessing. A save that was sent but
  not confirmed leaves the lease held as uncertain, so a retry stops too until
  a person checks the record.

The result carries a ``WrapReceipt`` (the receipt ``openadapt.wrap`` writes).
As with ``wrap``, ``signing_key=`` signs it; the default ``None`` signs with
this computer's ``openadapt trust init`` key when there is one and otherwise
writes a digest-only receipt; ``False`` never signs. The receipt holds a
SHA-256 of the item key, not the key. ``verify_wrap_receipt(result.receipt,
trusted_keys=[...])`` checks a signed receipt offline.

**The post-save check reopens the record.** A success banner can repeat the
typed values while the store dropped one of them, so the screen after the
save is not enough for ``VERIFIED``. The driver must be able to reopen the
record (``PlaywrightDriver(page, reopen_url=..., reopen_fields=...)`` opens
it in a new tab and reads each field from its own element), and the check
runs on the post-save screen and on the reopened record. The reopened
record must be read field by field: ``reopen_text(params)`` (or
``read_reopened(params, fields)``) returns a mapping of field selector, or
parameter name, to the value the record holds, and each field is compared
with its own entry only. An entry keyed by parameter name counts for a
field only when no other field has that parameter, so one stored value
can't stand for two fields. Page text is never evidence for a field of the
reopened record, because the value can show elsewhere on the page (a help
footer) after the store dropped it; it is read apart from the fields
(``ReopenedRecord.page_text``) and only searched for error words. A field
that wasn't read, or holds another value, stops the run and leaves the
lease held as uncertain. On
the post-save screen each field needs its own showing on top of every
showing the screen already had before the save (page chrome): a value found
only inside a longer value (a record ID ``LOT-ALPHA-101`` holding the name
``ALPHA``) does not count, and two fields with one value need it shown
twice. Error words are counted per surface: on the post-save screen
beyond their showings on this run's screen before the save, on the reopened
record beyond their showings on Run 1's reopened record. A driver that
can't reopen stops before anything is typed, unless
the caller passes ``require_reopen=False``; then the check reads only the
screen and the receipt says ``same_screen``, and a field the run clears
can't be checked there, so that run stops. Values are matched as whole
words on case- and space-folded text; an empty value is never taken as
shown. Nothing here names an application.

**Which clicks are saves.** The agent gets a recording driver with only
``goto``, ``fill``, ``click``, ``submit`` and ``screen_text``; the raw page
is not reachable through it, and its methods return None, so no page or
navigation response leaks out. A ``click`` goes through the held save when
its target is in ``commit_targets`` or the driver reports a submit control
(``PlaywrightDriver`` asks the page whether a click on the element submits
a form: the element itself, the button it sits inside, or the control its
label points at, by the browser's own ``type``, so a button with an unknown
``type`` attribute counts as a submit). The selector must match exactly one
element, and ``PlaywrightDriver`` clicks the element it asked about. Any
other click must be listed in ``safe_clicks``, even
before anything is typed (a form may be prefilled, and a script can save
from any element); otherwise it is refused and the run stops with nothing
sent. A listed click is sent only when the page answers that it doesn't
submit: one the page reports as a submit control, one whose role can't be
read, and any click on a driver with no ``is_submit_control`` are
refused. A compiled program never clicks its save control as a step, and
on replay each recorded click is checked again against the compiler's
current ``safe_clicks`` and the page: one no longer listed, or one the page
doesn't now answer is not a submit control, is not clicked and the run
stops before the save.

**Repairing a renamed field.** When a replayed ``fill`` step's selector no
longer matches, ``on_drift_repair(masked_dom, failed_selector)`` may propose
a new one. It sees only an outline of the page's form controls: their
labels and a few allowlisted attributes, with every word replaced by a
placeholder (``mask_dom_for_repair``) unless it names a kind of form
control or field ("email", "save") or the caller lists it in
``repair_labels`` (words of its own field definitions, such as
``("allergies",)``), and a local identifier per control. Words of recorded
selectors and addresses are not trusted: they can hold a record's data. Page text, other
attributes and option lists are dropped, so neither a typed value nor
other data on the page (other records, names, categories such as
"outpatient", identifiers) leaves the computer through it. The answer may
be a selector, whose placeholders are turned back into words on this
computer, or a control's local identifier (``c3``). A proposal that holds
a value of this run, or is a save control (``commit_target``,
``commit_targets``, or an element the page reports as a submit control),
is refused. The repaired field is still checked under its Run 1 selector
(``ProgramStep.field``): its value must be in that field of the reopened
record, so a repair that typed into another field (the notes box) can't
vouch for itself. The proposed selector is used for that one run; the
program file is updated only when the run ends ``VERIFIED``, under an
operating-system file lock held across the comparison and the
replacement, so two workers can't both replace it. Clicks are never
repaired.

``cloud_prepare_gate(base_url, api_key)`` builds an ``on_before_commit`` that
sends a zero-PHI copy of the staged card to a sign-off queue and waits for a
person to approve it. The card names each field by a local identifier and
the parameter it came from, never by the page's selector. It is checked on
this computer before it is queued; one that still shows a typed value is
not sent. Rejected, unanswered,
late (an approval after ``timeout_s``) or unreachable means no save.
Neither HTTP client follows a redirect, so the API key goes only to the
configured server.

This is the in-process path for a Python agent. The governed path, with
admission, canary runs and an MCP tool, is ``openadapt flow wrap``.
"""

from __future__ import annotations

import dataclasses
import enum
import hashlib
import hmac
import html
import inspect
import ipaddress
import json
import os
import re
import string
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Any, Protocol

from openadapt.transducer_concurrency import (
    BoundedSettleAndReconcile,
    ClaimDecision,
    LeaseClaim,
    LeaseUnavailable,
    ReadBack,
    RemoteWorkLease,
    SettleOutcome,
    SettleResult,
    SharedWorkLease,
    canonical_item_key,
    no_redirect_opener,
)
from openadapt.write_lens import LensSnapshot, WriteLens

__all__ = [
    "AutoCompiler",
    "AutoRunOutcome",
    "AutoRunResult",
    "CommitRejected",
    "CompiledProgram",
    "PlaywrightDriver",
    "ProgramStep",
    "ReopenedRecord",
    "StagedCard",
    "auto_compile",
    "cloud_prepare_gate",
    "mask_dom_for_repair",
    "zero_phi_prepare_card",
]

#: v2 adds each fill's ``field`` (its Run 1 selector) and checks the save
#: selector for record values. v3 keeps every error word and the count of each
#: on Run 1's reopened record, and refuses short record IDs inside selectors.
#: v4 refuses a record ID anywhere inside a target unless the target is in
#: ``reusable_targets`` (and records which ones were), and keeps the lines
#: that showed an error word on Run 1's reopened record instead of counts.
#: v5 decodes CSS escapes in a single pass and checks reopened errors across
#: adjacent lines without dropping known labels first.
#: An older file is refused, never replayed: it may leave a parameter untyped,
#: save through Run 1's record or skip an error word.
PROGRAM_SCHEMA = "openadapt.auto_compile.program/v6"

#: Words that mean a save went wrong on most screens. Each surface is judged
#: against its own earlier showings: the screen after the save against this
#: run's screen before it, the reopened record against Run 1's reopened
#: record. A label such as "required" on the form doesn't hide a new one.
DEFAULT_ERROR_MARKERS: tuple[str, ...] = (
    "error",
    "invalid",
    "failed",
    "required",
    "could not",
    "unable to",
    "not saved",
    "try again",
)

#: Parameter names that look like a record's own identifier.
_ID_SUFFIXES: tuple[str, ...] = ("_id", "_code", "_key", "_no", "_num", "_number")
_ID_NAMES: frozenset[str] = frozenset({"id", "key", "code", "number"})
_TERMINAL_ACTION_TYPES: frozenset[str] = frozenset(
    {"done", "answer", "infeasible", "finish", "terminate"}
)


class AutoRunOutcome(str, enum.Enum):
    """The one word an ``AutoRunResult`` carries."""

    @staticmethod
    def _generate_next_value_(
        name: str, start: int, count: int, last_values: list[Any]
    ) -> str:
        return name

    VERIFIED = enum.auto()
    STOPPED = enum.auto()
    DUPLICATE_SKIPPED = enum.auto()


class Driver(Protocol):
    """What the compiler needs from a page.

    Optional: ``goto(url)``; ``reopen_text(params)``, the reopened record's
    text (required for ``VERIFIED`` unless ``require_reopen=False``);
    ``is_submit_control(target)``; and ``dom()``, the page HTML that drift
    repair masks.
    """

    def fill(self, target: str, value: str) -> Any: ...

    def click(self, target: str) -> Any: ...

    def screen_text(self) -> str: ...


#: True when a click on ``el`` can submit a form: ``el`` itself, the button
#: or input it sits inside (a caption ``<span>`` inside a submit button
#: activates the button), the control a ``<label>`` around it points at, or
#: the element that Playwright's center pointer click on ``el`` actually hits
#: (e.g., a descendant submit button covering a container's center).
#: The browser's own ``type`` is read, not the attribute: a button whose
#: ``type`` attribute is missing or unknown (``type="save-now"``) submits.
_SUBMIT_CONTROL_JS = """el => {
  const submits = c => {
    if (!c) return false;
    const tag = c.tagName.toLowerCase();
    const type = String(c.type || '').toLowerCase();
    if (tag === 'input') return type === 'submit' || type === 'image';
    if (tag === 'button') return type === 'submit' && !!c.form;
    return false;
  };
  const activatesSubmit = node => {
    if (!node) return false;
    const hit = node.closest ? node.closest('button, input, label') : null;
    if (submits(node) || submits(hit)) return true;
    if (hit && hit.tagName.toLowerCase() === 'label') return submits(hit.control);
    return false;
  };
  const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
  if (style && (style.visibility === 'hidden' || style.visibility === 'collapse')) {
    return { role: 'unknown' };
  }
  for (let a = el; a && a.nodeType === 1; ) {
    const as = window.getComputedStyle ? window.getComputedStyle(a) : null;
    if (as && as.transform && as.transform !== 'none') {
      return { role: 'unknown' };
    }
    if (as && as.zoom && as.zoom !== 'normal') {
      const z = parseFloat(as.zoom);
      if (!Number.isFinite(z) || z !== 1) return { role: 'unknown' };
    }
    const p = a.parentElement;
    if (p) {
      a = p;
    } else {
      const ar = a.getRootNode ? a.getRootNode() : null;
      a = ar && ar.host ? ar.host : null;
    }
  }
  const bl = style ? (parseFloat(style.borderLeftWidth) || 0) : 0;
  const br = style ? (parseFloat(style.borderRightWidth) || 0) : 0;
  const bt = style ? (parseFloat(style.borderTopWidth) || 0) : 0;
  const bb = style ? (parseFloat(style.borderBottomWidth) || 0) : 0;
  if (
    !Number.isInteger(bl) || !Number.isInteger(br) ||
    !Number.isInteger(bt) || !Number.isInteger(bb)
  ) {
    return { role: 'unknown' };
  }
  const visiblePad = r => {
    if (!r || r.width <= 0 || r.height <= 0) return null;
    const padL = r.left + bl;
    const padR = r.right - br;
    const padT = r.top + bt;
    const padB = r.bottom - bb;
    if (padR <= padL || padB <= padT) return null;
    const left = Math.max(padL, 0);
    const right = Math.min(padR, window.innerWidth);
    const top = Math.max(padT, 0);
    const bottom = Math.min(padB, window.innerHeight);
    if (right <= left || bottom <= top) return null;
    return { padL, padT, left, right, top, bottom };
  };
  let rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
  if (!rect || rect.width <= 0 || rect.height <= 0) return { role: 'unknown' };
  let vis = visiblePad(rect);
  if (!vis && el.scrollIntoView) {
    el.scrollIntoView({ block: 'center', inline: 'center' });
    rect = el.getBoundingClientRect();
    vis = visiblePad(rect);
  }
  if (!vis) return { role: 'unknown' };
  const sx = window.scrollX;
  const sy = window.scrollY;
  if (!Number.isInteger(sx) || !Number.isInteger(sy)) {
    return { role: 'unknown' };
  }
  const dx = Math.floor((vis.left + vis.right) / 2 + sx);
  const dy = Math.floor((vis.top + vis.bottom) / 2 + sy);
  const cx = dx - sx;
  const cy = dy - sy;
  if (cx < vis.left || cx >= vis.right || cy < vis.top || cy >= vis.bottom) {
    return { role: 'unknown' };
  }
  const rx = cx - vis.padL;
  const ry = cy - vis.padT;
  const root = el.getRootNode ? el.getRootNode() : document;
  let target = (root && root.elementFromPoint)
    ? root.elementFromPoint(cx, cy)
    : document.elementFromPoint(cx, cy);
  if (!target) return { role: 'unknown' };
  let opaque = false;
  while (target && target.shadowRoot && target.shadowRoot.elementFromPoint) {
    const inner = target.shadowRoot.elementFromPoint(cx, cy);
    if (!inner || inner === target) break;
    target = inner;
  }
  let up = target;
  let hitsEl = false;
  let hitSubmit = false;
  const seenUp = new Set();
  while (up && !seenUp.has(up)) {
    seenUp.add(up);
    if (up === el) hitsEl = true;
    if (activatesSubmit(up)) hitSubmit = true;
    if (up.tagName && up.tagName.includes('-') && !up.shadowRoot) opaque = true;
    const parent = up.parentElement;
    if (parent) {
      up = parent;
    } else {
      const upRoot = up.getRootNode ? up.getRootNode() : null;
      up = upRoot && upRoot.host ? upRoot.host : null;
    }
  }
  if (!hitsEl) return { role: 'unknown' };
  if (hitSubmit) return { role: 'submit', dx, dy, rx, ry };
  const seen = new Set();
  const stack = [el];
  while (stack.length) {
    const cur = stack.pop();
    if (!cur || seen.has(cur)) continue;
    seen.add(cur);
    if (cur !== el) {
      if (submits(cur)) opaque = true;
      if (cur.tagName && cur.tagName.toLowerCase() === 'label' && submits(cur.control)) opaque = true;
    }
    if (cur.tagName && cur.tagName.includes('-') && !cur.shadowRoot) opaque = true;
    if (cur.shadowRoot) {
      for (const ch of cur.shadowRoot.children) stack.push(ch);
    }
    if (cur.children) {
      for (const ch of cur.children) stack.push(ch);
    }
  }
  return { role: opaque ? 'unknown' : 'safe', dx, dy, rx, ry };
}"""


_CDP_SUBMIT_OR_CLOSED_JS = """function() {
  const submits = node => {
    if (!node || !node.tagName) return false;
    const tag = node.tagName.toLowerCase();
    const type = String(node.type || '').toLowerCase();
    if (tag === 'input') return type === 'submit' || type === 'image';
    if (tag === 'button') return type === 'submit' && Boolean(node.form);
    return false;
  };
  let sawClosed = false;
  let cur = this && this.nodeType === 1 ? this : (this ? this.parentElement : null);
  while (cur) {
    const hit = cur.closest ? cur.closest('button, input, label') : null;
    if (submits(cur) || submits(hit)) return 'submit';
    if (hit && hit.tagName && hit.tagName.toLowerCase() === 'label' && submits(hit.control)) return 'submit';
    const root = cur.getRootNode ? cur.getRootNode() : null;
    if (root && root.host) {
      if (root.mode === 'closed') sawClosed = true;
      cur = root.host;
    } else {
      break;
    }
  }
  return sawClosed ? 'unknown' : 'safe';
}"""


_CDP_ANCESTORS_JS = """function() {
  const out = [];
  const seen = new Set();
  let c = this && this.nodeType === 1 ? this : (this ? this.parentElement : null);
  while (c && !seen.has(c)) {
    seen.add(c);
    out.push(c);
    const parent = c.parentElement;
    if (parent) {
      c = parent;
    } else {
      const root = c.getRootNode ? c.getRootNode() : null;
      c = root && root.host ? root.host : null;
    }
  }
  return out;
}"""


def _node_has_closed_shadow(node: Mapping[str, Any]) -> bool:
    for sr in node.get("shadowRoots") or ():
        if sr.get("shadowRootType") == "closed":
            return True
        if _node_has_closed_shadow(sr):
            return True
    for child in node.get("children") or ():
        if _node_has_closed_shadow(child):
            return True
    return False


#: For each element, True when no other element in the list is it, holds
#: it or sits inside it.
_DISTINCT_JS = """els => els.map((e, i) => els.every(
  (o, j) => i === j || (o !== e && !o.contains(e) && !e.contains(o))
))"""


#: A field's own value. A checkbox or radio button keeps the same ``value``
#: whether or not it is selected, so its state is read from ``checked``.
_READ_FIELD_JS = """el => {
  const tag = el.tagName.toLowerCase();
  if (tag === 'input') {
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (type === 'checkbox' || type === 'radio') return String(el.checked);
    return el.value;
  }
  if (tag === 'textarea' || tag === 'select') return el.value;
  return el.innerText;
}"""


def _check_reopened_page(tab: Any, response: Any, url: str) -> None:
    """Refuse a reopened page that is not the record asked for: an HTTP
    error, or a redirect off the record's route (a sign-in page, a list)."""
    status = getattr(response, "status", None)
    if isinstance(status, int) and not 200 <= status < 400:
        raise RuntimeError(f"the reopened record answered HTTP {status}")
    final = getattr(tab, "url", None)
    if isinstance(final, str) and final:
        want = urllib.parse.urlsplit(url)
        got = urllib.parse.urlsplit(final)
        # The query can name the record (``/record?id=R-1``): a redirect
        # that changes it may have opened another record.
        if (got.scheme, got.netloc, got.path, got.query) != (
            want.scheme,
            want.netloc,
            want.path,
            want.query,
        ):
            raise RuntimeError("the reopened record redirected off its address")


@dataclass(frozen=True)
class ReopenedRecord:
    """A read of the reopened record: each field's own value, and the page's
    text read separately.

    ``fields`` maps a form selector (or parameter name) to the value its own
    element holds; only these entries are evidence that a value was stored.
    ``page_text`` is searched for error words only (``Error: not saved``
    shown beside the fields), never for a field's value.
    """

    fields: Mapping[str, str]
    page_text: str = ""


class PlaywrightDriver:
    """A ``Driver`` over a Playwright ``Page`` (sync API).

    ``timeout_ms`` is short on purpose: a selector that no longer matches
    should stop the run quickly, not wait half a minute.

    ``reopen_url`` lets the post-save check reopen the saved record: a format
    string filled with the run's parameters (URL-quoted), such as
    ``"https://app.example/members/{member_id}"``, or a callable
    ``reopen_url(params) -> url``. The record is opened in a new tab of the
    same browser session, each field is read from its own element, and the
    tab closed. A field is read from the element ``reopen_fields`` names for
    its parameter (or its form selector), such as ``{"email":
    "#member-email"}``; without ``reopen_fields`` each field is read from the
    same selector it was typed into, as on an edit page. An input, textarea
    or select gives its value, any other element its text; a selector that
    matches no element, or several, leaves the field unread, and the run
    stops. Two fields read from one element are both left unread, also when
    two different selectors (``#email`` and ``input[name="email"]``) find
    the same element, or one field's element holds the other's: one element
    can't show that two fields were stored. The page's text is read
    too, for error words only (a ``ReopenedRecord``). ``reopen_fn(params)``
    replaces that with your own read and should return a ``ReopenedRecord``
    or a mapping of form selector (or parameter name) to the value the
    record holds: page text is never taken as a field's value, because the
    same text can show elsewhere on the page (a help footer, say). A
    subclass may also override ``reopen_text``. With none of these the
    driver can't reopen.

    A field repaired on a later run is read from where ``reopen_fields``
    names its parameter or its Run 1 selector, never from the repaired
    selector, so without ``reopen_fields`` a repaired field stays unread.

    The new tab is opened and closed once before anything is typed
    (``check_reopen``): a page from ``browser.new_page()`` can't open a
    second tab, so the run stops before the form is touched. Make the page
    with ``browser.new_context().new_page()`` instead.

    A click goes to exactly one element: a selector that matches several
    raises, so the element the page was asked about is the one clicked.
    """

    def __init__(
        self,
        page: Any,
        *,
        timeout_ms: float = 5000,
        reopen_url: str | Callable[[Mapping[str, Any]], str] | None = None,
        reopen_fn: Callable[[Mapping[str, Any]], Any] | None = None,
        reopen_fields: Mapping[str, str] | None = None,
    ) -> None:
        self.page = page
        self.timeout_ms = timeout_ms
        self.reopen_url = reopen_url
        self.reopen_fn = reopen_fn
        self.reopen_fields = dict(reopen_fields) if reopen_fields else None
        self._checked_reopen: tuple[str, str] | None = None

    @property
    def can_reopen(self) -> bool:
        return (
            self.reopen_url is not None
            or self.reopen_fn is not None
            or type(self).reopen_text is not PlaywrightDriver.reopen_text
        )

    def check_reopen(self, params: Mapping[str, Any] | None = None) -> bool:
        """True when the record can be reopened: for ``reopen_url``, opens a
        blank sibling tab in this page's context, validates the resolved URL in
        that trusted blank tab using the browser's own ``new URL()`` parser
        (never exposing the URL to the active page's scripts), caches it for
        verification, and closes the tab."""
        if not self.can_reopen:
            return False
        if self.reopen_fn is None and (
            type(self).reopen_text is PlaywrightDriver.reopen_text
        ):
            tab = self.page.context.new_page()
            try:
                if params is not None:
                    url = self._validate_reopen_url(params, evaluator=tab)
                    self._checked_reopen = (_sha256(dict(params)), url)
            finally:
                tab.close()
        return True

    def _reopen_address(self, params: Mapping[str, Any]) -> str:
        if self.reopen_url is None:
            raise RuntimeError("this driver has no reopen_url or reopen_fn")
        if callable(self.reopen_url):
            return str(self.reopen_url(dict(params)))
        used = {
            name.split(".")[0].split("[")[0]
            for _, name, _, _ in string.Formatter().parse(self.reopen_url)
            if name
        }
        for name in used:
            if name in params and str(params[name]) in ("", ".", ".."):
                # Quoting leaves "." and ".." as they are, and the browser
                # resolves them as path segments: /records/.. is the list,
                # not a record.
                raise ValueError(
                    f"reopen_url parameter {name!r} is empty or a dot segment"
                )
        quoted = {k: urllib.parse.quote(str(v), safe="") for k, v in params.items()}
        return self.reopen_url.format(**quoted)

    def _validate_reopen_url(
        self, params: Mapping[str, Any], *, evaluator: Any = None
    ) -> str:
        url = self._reopen_address(params)
        if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
            raise ValueError("reopen_url is not a valid absolute http/https URL")
        evaluate = getattr(evaluator, "evaluate", None)
        if callable(evaluate):
            try:
                ok = evaluate(
                    "u => { const p = new URL(u); return (p.protocol === 'http:' || p.protocol === 'https:') && p.hostname.length > 0; }",
                    url,
                )
            except Exception as exc:
                raise ValueError(
                    "reopen_url is not a valid absolute http/https URL"
                ) from exc
            if ok is not True:
                raise ValueError(
                    "reopen_url must resolve to an absolute http/https URL"
                )
            return url
        try:
            parsed = urllib.parse.urlsplit(url)
            port = parsed.port
        except ValueError as exc:
            raise ValueError(
                "reopen_url is not a valid absolute http/https URL"
            ) from exc
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.netloc
            or not parsed.hostname
        ):
            raise ValueError("reopen_url must resolve to an absolute http/https URL")
        if port is not None and not (1 <= port <= 65535):
            raise ValueError("reopen_url has an out-of-range port")
        host = parsed.hostname.rstrip(".")
        if (
            host
            and all(part.isdigit() for part in host.split(".") if part)
            and "." in host
        ):
            try:
                ipaddress.IPv4Address(host)
            except ValueError as exc:
                raise ValueError(
                    "reopen_url is not a valid absolute http/https URL"
                ) from exc
        return url

    def _resolved_reopen_url(self, params: Mapping[str, Any]) -> str:
        key = _sha256(dict(params))
        if self._checked_reopen is not None and self._checked_reopen[0] == key:
            return self._checked_reopen[1]
        return self._validate_reopen_url(params)

    def reopen_text(self, params: Mapping[str, Any]) -> Any:
        """The reopened record's page text (or ``reopen_fn``'s answer, a
        mapping kept as it is)."""
        if self.reopen_fn is not None:
            got = self.reopen_fn(dict(params))
            if isinstance(got, ReopenedRecord):
                return got
            return dict(got) if isinstance(got, Mapping) else str(got)
        tab = self.page.context.new_page()
        try:
            url = self._resolved_reopen_url(params)
            _check_reopened_page(tab, tab.goto(url, timeout=self.timeout_ms), url)
            return str(tab.inner_text("body", timeout=self.timeout_ms))
        finally:
            tab.close()

    def read_reopened(
        self, params: Mapping[str, Any], fields: Mapping[str, str | None]
    ) -> Any:
        """Each field's own value in the reopened record.

        ``fields`` maps each form selector to its parameter name (None for a
        constant). Returns a ``ReopenedRecord`` keyed by form selector; a
        field whose element can't be found once, or whose element another
        field also reads, is left out.
        """
        if self.reopen_fn is not None or (
            type(self).reopen_text is not PlaywrightDriver.reopen_text
        ):
            return self.reopen_text(params)
        tab = self.page.context.new_page()
        try:
            url = self._resolved_reopen_url(params)
            _check_reopened_page(tab, tab.goto(url, timeout=self.timeout_ms), url)
            places: dict[str, str] = {}
            for target, param in fields.items():
                if self.reopen_fields is None:
                    where: str | None = target
                else:
                    where = self.reopen_fields.get(
                        param or "", self.reopen_fields.get(target)
                    )
                if where:
                    places[target] = where
            handles: dict[str, Any] = {}
            for target, where in places.items():
                found = tab.locator(where)
                if found.count() == 1:
                    handles[target] = found.element_handle(timeout=self.timeout_ms)
            # Two selectors can find one element (``#email`` and
            # ``input[name="email"]``), or one field's element can hold
            # another's: such fields are left unread.
            alone = tab.evaluate(_DISTINCT_JS, list(handles.values()))
            out: dict[str, str] = {}
            for (target, handle), ok in zip(handles.items(), alone, strict=True):
                if ok:
                    out[target] = str(handle.evaluate(_READ_FIELD_JS))
            page_text = str(tab.inner_text("body", timeout=self.timeout_ms))
            return ReopenedRecord(fields=out, page_text=page_text)
        finally:
            tab.close()

    def _one(self, target: str) -> Any:
        """The one element ``target`` matches; raises when it matches none
        or several."""
        locator = self.page.locator(target)
        count = locator.count()
        if count != 1:
            raise LookupError(f"{target} matches {count} elements, not one")
        return locator.element_handle(timeout=self.timeout_ms)

    def _classify_click_handle(
        self, handle: Any
    ) -> tuple[str, dict[str, float] | None]:
        """Return ``(role, position)`` where ``role`` is ``'submit'`` for a
        confirmed submit control at the hit point, ``'safe'`` for an ordinary
        click target confirmed free of submit controls and opaque closed shadow
        roots, or ``'unknown'`` when the target cannot be classified. When
        ``position`` is present it is the exact element-relative point verified
        by classification, so dispatch clicks the same point."""
        probe = handle.evaluate(_SUBMIT_CONTROL_JS)
        if probe is True:
            return "submit", None
        if probe is False:
            return "safe", None
        if not isinstance(probe, Mapping):
            return "unknown", None
        js_role = probe.get("role")
        dx = probe.get("dx")
        dy = probe.get("dy")
        rx = probe.get("rx")
        ry = probe.get("ry")
        pos = (
            {"x": float(rx), "y": float(ry)}
            if isinstance(rx, (int, float)) and isinstance(ry, (int, float))
            else None
        )
        if js_role == "submit":
            return "submit", pos
        if js_role not in ("safe", "unknown"):
            return "unknown", None
        if not (isinstance(dx, (int, float)) and isinstance(dy, (int, float))):
            return "unknown", None
        context = getattr(self.page, "context", None)
        new_cdp = getattr(context, "new_cdp_session", None)
        if not callable(new_cdp):
            return (js_role, pos if js_role == "safe" else None)
        cdp = new_cdp(self.page)
        try:
            loc = cdp.send("DOM.getNodeForLocation", {"x": int(dx), "y": int(dy)})
            backend_id = loc.get("backendNodeId")
            if backend_id is None:
                return "unknown", None
            resolved = cdp.send("DOM.resolveNode", {"backendNodeId": backend_id})
            obj_id = (resolved.get("object") or {}).get("objectId")
            if not obj_id:
                return "unknown", None
            out = cdp.send(
                "Runtime.callFunctionOn",
                {
                    "objectId": obj_id,
                    "functionDeclaration": _CDP_SUBMIT_OR_CLOSED_JS,
                    "returnByValue": True,
                },
            )
            cdp_role = (out.get("result") or {}).get("value")
            if cdp_role == "submit":
                return "submit", pos
            if cdp_role != "safe":
                return "unknown", None
            desc = cdp.send(
                "DOM.describeNode",
                {"backendNodeId": backend_id, "depth": -1, "pierce": True},
            )
            if _node_has_closed_shadow(desc.get("node") or {}):
                return "unknown", None
            anc = cdp.send(
                "Runtime.callFunctionOn",
                {
                    "objectId": obj_id,
                    "functionDeclaration": _CDP_ANCESTORS_JS,
                    "returnByValue": False,
                },
            )
            anc_id = (anc.get("result") or {}).get("objectId")
            if not anc_id:
                return "unknown", None
            props = cdp.send(
                "Runtime.getProperties",
                {"objectId": anc_id, "ownProperties": True},
            )
            for prop in props.get("result") or ():
                if not str(prop.get("name", "")).isdigit():
                    continue
                item_oid = (prop.get("value") or {}).get("objectId")
                if not item_oid:
                    continue
                anc_desc = cdp.send(
                    "DOM.describeNode", {"objectId": item_oid, "depth": 0}
                )
                if _node_has_closed_shadow(anc_desc.get("node") or {}):
                    return "unknown", None
            return ("unknown", None) if js_role == "unknown" else ("safe", pos)
        except Exception:
            return "unknown", None
        finally:
            _quietly(cdp.detach)

    def is_submit_control(self, target: str) -> bool | None:
        """``True`` when ``target`` is a confirmed submit control, ``False``
        when confirmed not to submit, or ``None`` when its role is opaque or
        cannot be classified (which callers refuse without clicking or saving).
        Raises when ``target`` matches no element or several."""
        role, _ = self._classify_click_handle(self._one(target))
        if role == "submit":
            return True
        if role == "safe":
            return False
        return None

    def click_unless_submit(self, target: str) -> Any:
        """Click ``target`` only if the element is confirmed not to submit,
        asking and clicking the same element at the same point. Raises
        otherwise."""
        handle = self._one(target)
        role, pos = self._classify_click_handle(handle)
        if role == "submit":
            raise RuntimeError(f"{target} submits its form; it was not clicked")
        if role != "safe":
            raise RuntimeError(
                f"the role of {target} could not be read; it was not clicked"
            )
        if pos is not None:
            return handle.click(position=pos, timeout=self.timeout_ms)
        return handle.click(timeout=self.timeout_ms)

    def dom(self) -> str:
        return str(self.page.content())

    def goto(self, url: str) -> Any:
        return self.page.goto(url)

    def fill(self, target: str, value: str) -> Any:
        return self.page.fill(target, value, timeout=self.timeout_ms)

    def click(self, target: str) -> Any:
        return self.page.click(target, timeout=self.timeout_ms, strict=True)

    def screen_text(self) -> str:
        return str(self.page.inner_text("body"))


class CommitRejected(Exception):
    """Raised inside Run 1 when the save may not be sent."""


@dataclass(frozen=True)
class StagedCard:
    """What ``on_before_commit`` sees before Run 1's save is sent."""

    workflow_id: str
    app: str
    item_key: str
    commit_target: str
    fields: Mapping[str, str]
    params: Mapping[str, Any]
    steps: tuple[ProgramStep, ...]


@dataclass(frozen=True)
class ProgramStep:
    """One replayable step. A ``fill`` takes its value from ``param`` when set.

    ``field`` is a fill's selector on Run 1. A drift repair changes
    ``target`` and keeps ``field``, so the post-save check reads the field
    the program was compiled for, not wherever the repair typed. ``check``
    is not used: what a run checks comes from the values that run types.
    """

    op: str
    target: str
    value: str | None = None
    param: str | None = None
    check: bool = False
    field: str | None = None

    @property
    def identity(self) -> str:
        """The field this step fills, the same before and after a repair."""
        return self.field or self.target

    def to_json(self) -> dict[str, Any]:
        return {
            "op": self.op,
            "target": self.target,
            "value": self.value,
            "param": self.param,
            "check": self.check,
            "field": self.field,
        }

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> ProgramStep:
        return cls(
            op=str(raw["op"]),
            target=str(raw["target"]),
            value=None if raw.get("value") is None else str(raw["value"]),
            param=None if raw.get("param") is None else str(raw["param"]),
            check=bool(raw.get("check", False)),
            field=None if raw.get("field") is None else str(raw["field"]),
        )


@dataclass(frozen=True)
class CompiledProgram:
    """A workflow compiled from one verified Run 1."""

    workflow_id: str
    app: str
    steps: tuple[ProgramStep, ...]
    commit_target: str
    params: tuple[str, ...]
    item_key_fields: tuple[str, ...]
    error_markers: tuple[str, ...]
    check_reopened: bool
    source_trace_sha256: str
    #: Each line of Run 1's verified reopened record that showed an error
    #: word, as a SHA-256 of the folded line with Run 1's values taken out,
    #: and how often it showed. A later reopened record may show an error word
    #: only on such a line, and no more often.
    reopened_error_lines: Mapping[str, int] = field(default_factory=dict)
    #: Targets that hold a record value only as a short piece (record ``e``
    #: in ``#email``) and were compiled because ``reusable_targets`` listed
    #: them. A replay stops when one is no longer listed.
    reusable_targets: tuple[str, ...] = ()

    def body(self) -> dict[str, Any]:
        return {
            "schema": PROGRAM_SCHEMA,
            "workflow_id": self.workflow_id,
            "app": self.app,
            "steps": [s.to_json() for s in self.steps],
            "commit_target": self.commit_target,
            "params": list(self.params),
            "item_key_fields": list(self.item_key_fields),
            "error_markers": list(self.error_markers),
            "check_reopened": self.check_reopened,
            "source_trace_sha256": self.source_trace_sha256,
            "reopened_error_lines": dict(sorted(self.reopened_error_lines.items())),
            "reusable_targets": list(self.reusable_targets),
        }

    @property
    def sha256(self) -> str:
        return _sha256(self.body())

    def to_json(self) -> dict[str, Any]:
        return {**self.body(), "sha256": self.sha256}

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> CompiledProgram:
        """Load a program; a wrong schema or a SHA-256 that doesn't match raises."""
        if raw.get("schema") != PROGRAM_SCHEMA:
            raise ValueError(
                f"not a {PROGRAM_SCHEMA} program ({raw.get('schema')!r}); an "
                "older program is never replayed: delete the file to compile again"
            )
        program = cls(
            workflow_id=str(raw["workflow_id"]),
            app=str(raw["app"]),
            steps=tuple(ProgramStep.from_json(s) for s in raw["steps"]),
            commit_target=str(raw["commit_target"]),
            params=tuple(str(p) for p in raw["params"]),
            item_key_fields=tuple(str(p) for p in raw["item_key_fields"]),
            error_markers=tuple(str(m) for m in raw["error_markers"]),
            check_reopened=bool(raw["check_reopened"]),
            source_trace_sha256=str(raw["source_trace_sha256"]),
            reopened_error_lines={
                str(k): int(v) for k, v in raw["reopened_error_lines"].items()
            },
            reusable_targets=tuple(str(t) for t in raw["reusable_targets"]),
        )
        if program.sha256 != raw.get("sha256"):
            raise ValueError("program file was changed after it was compiled")
        return program

    def item_key(self, params: Mapping[str, Any]) -> str:
        return canonical_item_key(*(params[k] for k in self.item_key_fields))


@dataclass(frozen=True)
class AutoRunResult:
    """What one ``AutoCompiler.run`` did."""

    outcome: AutoRunOutcome
    mode: str
    workflow_id: str
    app: str
    item_key: str
    agent_calls: int
    submits: int
    reason: str
    receipt: Any
    compiled: bool = False
    program_path: Path | None = None
    program_sha256: str | None = None
    settle: SettleResult | None = None
    repaired: tuple[tuple[str, str], ...] = ()

    @property
    def verified(self) -> bool:
        return self.outcome is AutoRunOutcome.VERIFIED


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _sha256(payload: Any) -> str:
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _fold(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _shows(value: str, text: str) -> bool:
    """True when ``value`` appears in ``text`` as whole words."""
    needle = _fold(value)
    if not needle:
        return False
    return re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", _fold(text)) is not None


def _own_showings(value: str, text: str, others: Any) -> int:
    """How often ``value`` appears in ``text`` as whole words outside every
    longer string in ``others`` that contains it.

    A record ID ``LOT-ALPHA-101`` shows the word ``ALPHA``, but it is not
    evidence that a name field holding ``ALPHA`` was stored.
    """
    needle = _fold(value)
    if not needle:
        return 0
    folded = _fold(text)
    covering = sorted(
        {o for o in (_fold(str(x)) for x in others) if needle in o and o != needle},
        key=len,
        reverse=True,
    )
    for other in covering:
        folded = re.sub(rf"(?<!\w){re.escape(other)}(?!\w)", "  ", folded)
    return len(re.findall(rf"(?<!\w){re.escape(needle)}(?!\w)", folded))


def _markers_in(text: str, markers: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(m for m in markers if _shows(m, text))


def _marker_counts(text: str, markers: tuple[str, ...]) -> dict[str, int]:
    """How often each of ``markers`` shows in ``text`` as whole words."""
    folded = _fold(text)
    out = {}
    for marker in markers:
        needle = _fold(marker)
        if needle:
            out[marker] = len(re.findall(rf"(?<!\w){re.escape(needle)}(?!\w)", folded))
    return out


def _error_lines(
    text: str, markers: tuple[str, ...]
) -> tuple[dict[str, int], dict[str, tuple[str, ...]]]:
    """Digest and count each line of ``text`` that shows any error marker,
    along with the markers on each digest."""
    counts: dict[str, int] = {}
    by_digest: dict[str, tuple[str, ...]] = {}
    for raw in text.splitlines():
        cleaned = _fold(raw)
        if not cleaned:
            continue
        found = _markers_in(cleaned, markers)
        if not found:
            continue
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        counts[digest] = counts.get(digest, 0) + 1
        by_digest[digest] = found
    return counts, by_digest


_CSS_ESCAPE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})[ \t\r\n\f]?|([^\n\r\f0-9a-fA-F]))")


def _css_unescape(text: str) -> str:
    """Decode CSS identifier escapes (``\\:``, ``\\3a ``, ``\\\\``) in a single
    pass so record IDs escaped in a selector are still recognized."""

    def _one(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            code = int(match.group(1), 16)
            return chr(code) if 1 <= code <= 0x10FFFF else "\ufffd"
        return match.group(2)

    return _CSS_ESCAPE.sub(_one, text)


def _key_fields(
    params: Mapping[str, Any], key: tuple[str, ...] | None
) -> tuple[str, ...]:
    """The parameters that name the record: ``key`` when given, else the
    id-like ones, else all of them."""
    if key is not None:
        missing = [k for k in key if k not in params]
        if missing:
            raise KeyError(f"key fields not in params: {missing}")
        return tuple(key)
    return _idish(params) or tuple(sorted(params))


def _idish(params: Mapping[str, Any]) -> tuple[str, ...]:
    """The parameters whose names look like a record's own identifier."""
    return tuple(
        k
        for k in sorted(params)
        if k.casefold() in _ID_NAMES or k.casefold().endswith(_ID_SUFFIXES)
    )


def _holds(target: str, value: str, *, record: bool = False) -> bool:
    """True when the step target ``target`` (an address or a selector) holds
    ``value``: anywhere in it for a value of three or more characters, else
    as a whole word with ``_`` and ``-`` taken as separators. A ``record``
    value (one that names the record) is found anywhere in it, whatever its
    length or the letters around it: record ``Q`` is in ``#saveQ`` and
    record ``7`` in ``#save17``, because nothing tells a short ID apart from
    the rest of a selector. Checked on the URL-unquoted target too."""
    needle = _fold(value)
    if not needle:
        return False
    unquoted = urllib.parse.unquote_plus(target)
    for text in {
        target,
        unquoted,
        _css_unescape(target),
        _css_unescape(unquoted),
    }:
        folded = _fold(text)
        if (record or len(needle) >= 3) and needle in folded:
            return True
        spaced = re.sub(r"[_\-]+", " ", folded)
        if _shows(needle, folded) or _shows(re.sub(r"[_\-]+", " ", needle), spaced):
            return True
    return False


def _held_values(
    target: str,
    values: Mapping[str, str],
    record_keys: Any,
    reusable: Any = (),
) -> tuple[list[str], bool]:
    """The parameters whose value ``target`` holds, and whether ``target``
    was let through only because it is in ``reusable``.

    A target listed in ``reusable`` (the caller's ``reusable_targets``) is
    the same for every record, so a record value found inside it only as a
    short piece (record ``e`` in ``#email``) is not counted. A value found
    by the ordinary rule always is.
    """
    inside: list[str] = []
    waived = False
    for name, value in values.items():
        if _holds(target, value):
            inside.append(name)
        elif name in record_keys and _holds(target, value, record=True):
            if target in reusable:
                waived = True
            else:
                inside.append(name)
    return sorted(inside), waived


def _plain_click(driver: Any, target: str) -> Any:
    """Click ``target``, a control the page said doesn't submit. A driver
    with ``click_unless_submit`` asks again and clicks that same element."""
    checked = getattr(driver, "click_unless_submit", None)
    if callable(checked):
        return checked(target)
    return driver.click(target)


def _reopener(
    driver: Any, params: Mapping[str, Any]
) -> tuple[Callable[[Mapping[str, str | None]], Any] | None, str]:
    """A read of the reopened record, given ``{form selector: parameter}``,
    or ``(None, detail)`` when the driver can't reopen (no ``reopen_text``,
    ``can_reopen`` is False, or ``check_reopen`` fails or doesn't answer True).
    This runs before anything is typed. ``read_reopened(params, fields)`` is
    used when the driver has it."""
    from openadapt_flow.verdict import Errored, Observed, observe

    reopen = getattr(driver, "reopen_text", None)
    if not callable(reopen) or getattr(driver, "can_reopen", True) is False:
        return None, ""
    check = getattr(driver, "check_reopen", None)
    if callable(check):
        takes_params = False
        try:
            sig = inspect.signature(check)
            positional = [
                p
                for p in sig.parameters.values()
                if p.kind
                in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
            ]
            has_varargs = any(
                p.kind is inspect.Parameter.VAR_POSITIONAL
                for p in sig.parameters.values()
            )
            takes_params = bool(positional) or has_varargs
        except (TypeError, ValueError):
            takes_params = False
        ready = observe(
            (lambda: check(dict(params))) if takes_params else (lambda: check())
        )
        if isinstance(ready, Errored):
            detail = ready.reason
            for v in params.values():
                sv = str(v).strip()
                if not sv:
                    continue
                for form in (
                    sv,
                    urllib.parse.quote(sv, safe=""),
                    urllib.parse.quote_plus(sv),
                ):
                    if form and form in detail:
                        detail = detail.replace(form, "(redacted)")
            return None, f"{ready.exc_type}: {detail}"
        if not isinstance(ready, Observed) or ready.value is not True:
            return None, ""
    frozen = dict(params)
    by_field = getattr(driver, "read_reopened", None)
    if callable(by_field):
        return (lambda fields: by_field(dict(frozen), dict(fields))), ""
    return (lambda _fields: reopen(dict(frozen))), ""


#: Untrusted page words are never passed through by default; a repair sees
#: local control IDs (``data-oa-control="cN"``), form tags, and only the words
#: explicitly listed by the caller in ``repair_labels``.
_FORM_VOCAB: frozenset[str] = frozenset()
_PLACEHOLDER = re.compile(r"SYM_[0-9A-F]{8}")
_WORD = re.compile(r"SYM_[0-9A-F]{8}|\w+|[^\s\w]+")
_ID_ATTR_TOKEN = re.compile(r"SYM_[0-9A-F]{8}|\w+|[^\s\w-]+")
_SELECTOR_TOKEN = re.compile(r"""SYM_[0-9A-F]{8}|\w+|[^\s\w#.\-:\[\]()="',/>]+""")
_ID_ATTRS = frozenset({"id", "for"})
_CONTROL_ID = re.compile(r"""^(?:\[data-oa-control=["']?(c\d+)["']?\]|(c\d+))$""")
#: The only tags and attributes a repair agent sees. Everything else (table
#: cells, links, option lists, prefilled values, data-* attributes, custom
#: tags) is dropped, so other records' data and identifiers can't ride along.
_REPAIR_TAGS = frozenset(
    {"form", "fieldset", "legend", "label", "input", "select", "textarea", "button"}
)
_REPAIR_ATTRS = ("id", "name", "type", "role", "for", "aria-label", "placeholder")
#: Tags whose text is shown (masked): a control's own caption.
_REPAIR_TEXT_TAGS = frozenset({"label", "legend", "button"})
_CONTROL_TAGS = frozenset({"input", "select", "textarea", "button"})
_VOID_TAGS = frozenset({"input"})


class _RepairMask:
    """One page's control outline for drift repair.

    Only form controls, their labels and allowlisted attributes stay. Every
    word in an attribute value or caption becomes a placeholder
    (``SYM_1A2B3C4D``) unless it is in ``_FORM_VOCAB`` or ``trusted`` (the
    caller's ``repair_labels``), and a word from any of
    ``values`` always does. Each control also gets a local identifier
    (``data-oa-control="c3"``) that a repair may answer with. The
    placeholders come from an HMAC under a key made for this one mask.
    """

    def __init__(self, values: Any, trusted: Any = ()) -> None:
        self.allowed = _FORM_VOCAB | {str(w).casefold() for w in trusted}
        self.values = sorted(
            {str(v) for v in values if v is not None and str(v).strip()},
            key=lambda v: (-len(v), v),
        )
        self._key = os.urandom(32)
        self._secret = {w.casefold() for v in self.values for w in _WORD.findall(v)}
        self._to_sym: dict[str, str] = {}
        self.tokens: dict[str, str] = {}
        #: Local control id -> the selector it stands for on this page.
        self.controls: dict[str, str | None] = {}

    def _symbol(self, match: re.Match[str]) -> str:
        word = match.group(0)
        if word in self.tokens:
            return word
        low = word.casefold()
        if low in self.allowed and low not in self._secret:
            return word
        known = self._to_sym.get(word)
        if known is not None:
            return known
        digest = hmac.new(self._key, word.encode("utf-8"), hashlib.sha256)
        sym = "SYM_" + digest.hexdigest()[:8].upper()
        if sym in self.tokens:
            raise ValueError("placeholder collision; refusing to mask this page")
        self._to_sym[word] = sym
        self.tokens[sym] = word
        return sym

    def text(self, text: str) -> str:
        return _WORD.sub(self._symbol, text)

    def attr_text(self, attr: str, text: str) -> str:
        if attr in _ID_ATTRS:
            return _ID_ATTR_TOKEN.sub(self._symbol, text)
        return _WORD.sub(self._symbol, text)

    def selector_text(self, text: str) -> str:
        return _SELECTOR_TOKEN.sub(self._symbol, text)

    def _selector(self, tag: str, attrs: Mapping[str, str]) -> str | None:
        if attrs.get("id"):
            return "#" + _css_ident(attrs["id"])
        if attrs.get("name"):
            return f'{tag}[name="{_css_string(attrs["name"])}"]'
        return None

    def html(self, page: str) -> str:
        from html.parser import HTMLParser

        mask = self
        out: list[str] = []

        class Outline(HTMLParser):
            def __init__(self) -> None:
                super().__init__(convert_charrefs=True)
                self.captions = 0
                self.hidden = 0  # inside script, style, option or textarea

            def handle_starttag(
                self, tag: str, raw: list[tuple[str, str | None]]
            ) -> None:
                if tag in ("script", "style", "option", "textarea", "template"):
                    self.hidden += 1
                if tag not in _REPAIR_TAGS:
                    return
                attrs = {k: v or "" for k, v in raw if k in _REPAIR_ATTRS}
                parts = [
                    f'{k}="{html.escape(mask.attr_text(k, v))}"'
                    for k, v in attrs.items()
                ]
                if tag in _CONTROL_TAGS:
                    cid = f"c{len(mask.controls) + 1}"
                    mask.controls[cid] = mask._selector(tag, attrs)
                    parts.append(f'data-oa-control="{cid}"')
                out.append(f"<{tag}" + "".join(" " + p for p in parts) + ">")
                if tag in _REPAIR_TEXT_TAGS:
                    self.captions += 1

            def handle_startendtag(
                self, tag: str, raw: list[tuple[str, str | None]]
            ) -> None:
                self.handle_starttag(tag, raw)
                if tag not in _VOID_TAGS:
                    self.handle_endtag(tag)

            def handle_endtag(self, tag: str) -> None:
                if tag in ("script", "style", "option", "textarea", "template"):
                    self.hidden = max(0, self.hidden - 1)
                if tag in _REPAIR_TAGS and tag not in _VOID_TAGS:
                    out.append(f"</{tag}>")
                    if tag in _REPAIR_TEXT_TAGS:
                        self.captions = max(0, self.captions - 1)

            def handle_data(self, data: str) -> None:
                if self.captions and not self.hidden and data.strip():
                    out.append(html.escape(mask.text(" ".join(data.split()))))

        parser = Outline()
        parser.feed(page)
        parser.close()
        masked = "".join(out)
        self.check(masked)
        return masked

    def check(self, masked: str) -> None:
        """Raise ``ValueError`` when a value can still be read from ``masked``,
        also after HTML-unescaping and URL-unquoting it."""
        readable = html.unescape(urllib.parse.unquote_plus(masked))
        for value in self.values:
            if _shows(value, readable):
                raise ValueError("a typed value can still be read after masking")

    def unmask(self, text: str) -> str:
        """A repair's answer in this page's terms: a local control id
        (``c3``) becomes that control's selector, placeholders their words."""
        local = _CONTROL_ID.match(text.strip())
        if local is not None:
            return self.controls.get(local.group(1) or local.group(2)) or ""
        return _PLACEHOLDER.sub(lambda m: self.tokens.get(m.group(0), m.group(0)), text)


def _css_ident(word: str) -> str:
    return re.sub(r"([^\w-])", lambda m: "\\" + m.group(1), word)


def _css_string(word: str) -> str:
    return word.replace("\\", "\\\\").replace('"', '\\"')


def mask_dom_for_repair(
    html_text: str, raw_values: Any, *, trusted_words: Any = ()
) -> tuple[str, dict[str, str]]:
    """An outline of the form controls in ``html_text``, with every word that
    isn't a form-control word (or one of ``trusted_words``) replaced.

    Returns ``(masked, tokens)``. ``tokens`` maps each ``SYM_XXXXXXXX``
    placeholder back to its word and stays on this computer. Only form
    controls (``input``, ``select``, ``textarea``, ``button``), their
    ``label``, ``legend``, ``fieldset`` and ``form``, the attributes
    ``id name type role for aria-label placeholder`` and the captions of
    labels and buttons are kept, so a repair agent can still find a control
    by its ``id`` or label ("email", "save"). A word that could be a
    record's data ("outpatient" in an unrelated record's caption) is
    replaced too, unless the caller lists it in ``trusted_words`` because
    its own field definitions use it. Everything else is dropped:
    table cells and other page text, links, option lists, prefilled values,
    other attributes (``data-*`` names can hold a record identifier),
    scripts, styles and comments. Each control carries a local
    ``data-oa-control="cN"`` the repair may answer with. A word that is
    part of any value in ``raw_values`` is always replaced, even a common
    form word.

    After masking, the text is unescaped and unquoted and searched again; if
    any value can still be read from it, ``ValueError`` is raised and nothing
    should be sent.
    """
    mask = _RepairMask(raw_values, trusted_words)
    return mask.html(html_text), dict(mask.tokens)


def _action_field(action: Any, *names: str) -> Any:
    for name in names:
        value = (
            action.get(name)
            if isinstance(action, Mapping)
            else getattr(action, name, None)
        )
        if value is not None:
            return value
    return None


def _try_lock(fd: int) -> bool:
    """Take an exclusive lock on ``fd`` without waiting; False when held."""
    try:
        import fcntl
    except ImportError:  # Windows
        import msvcrt

        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@contextmanager
def _file_lock(lock: Path, *, timeout_s: float = 10.0) -> Iterator[None]:
    """Hold an exclusive lock on the file ``lock`` across processes.

    The operating system owns the lock (``flock``, or ``msvcrt.locking`` on
    Windows): it is held for as long as this holder keeps the file open,
    however slow or suspended it is, and freed when the holder exits or
    dies. The file is never deleted, so one holder can't remove another's
    lock. Raises ``TimeoutError`` when another holder keeps it past
    ``timeout_s``.
    """
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + timeout_s
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{lock} is held by another process")
            time.sleep(0.01)
        yield
    finally:
        # Closing the file frees the lock.
        os.close(fd)


def _quietly(call: Callable[[], Any]) -> Any:
    """Run a best-effort lease call; an error is not a crash after a save."""
    from openadapt_flow.verdict import observe

    return observe(call)


@dataclass
class _ScreenCheck:
    """The post-save check: these values on screen, none of these markers.

    ``context`` holds the run's other values (its parameters): a field's
    value found only inside one of them, or inside another field's value,
    is not evidence for that field. A reopened read may return a mapping of
    field to value (or a ``ReopenedRecord``) instead of text; then each
    field is judged on its own entry only. An entry keyed by parameter name
    counts for a field only when no other field checked here has that
    parameter, so one stored value can't stand for two fields. An empty
    expected value (a field cleared on purpose) is checked on the reopened
    record only, where its field must be read and be empty.
    """

    app: str
    run_id: str
    expected: Mapping[str, str]
    markers: tuple[str, ...]
    reopen: Callable[[Mapping[str, str | None]], Any] | None
    context: tuple[str, ...] = ()
    #: Each field's parameter name, so a read keyed by parameter also counts.
    aliases: Mapping[str, str] = field(default_factory=dict)
    #: The screen just before the save: a value it already showed (page
    #: chrome, a help footer) is not evidence on the screen after it, and an
    #: error word counts there only beyond its showings on it.
    baseline: str = ""
    #: Each error-bearing line (by SHA-256 of the value-scrubbed folded line)
    #: that may show on the reopened record and how often: Run 1's own
    #: pre-save screen on Run 1, Run 1's reopened record after that.
    reopened_floor: Mapping[str, int] = field(default_factory=dict)
    #: Each error-bearing line's count on the last reopened read.
    reopened_lines: dict[str, int] = field(default_factory=dict)
    #: Watched fields (``AutoCompiler.watch_fields``), read in the same
    #: reopen as the written fields, and the check over that one read: why
    #: the save changed a field it didn't write, or "". Part of the
    #: read-back, so a save that clobbered a sibling never settles as
    #: committed, and both checks judge one snapshot of the record.
    watch: tuple[str, ...] = ()
    lens: Callable[[Mapping[str, str] | None], str] | None = None
    passed: bool = False
    refuted: bool = False
    reason: str = "not run"

    @property
    def checked_how(self) -> str:
        return "reopened" if self.reopen is not None else "same_screen"

    def read(self, screen: Callable[[], Any]) -> ReadBack:
        """One read of the screen (and the reopened record), folded by the
        verdict kernel: PRESENT only when every obligation holds."""
        from openadapt_flow.verdict import (
            Missing,
            Obligations,
            Observed,
            Result,
            Status,
            Subject,
            observe,
            settle,
        )

        surfaces: list[tuple[str, Callable[[], Any]]] = [("post_save_screen", screen)]
        shot: dict[str, Mapping[str, str] | None] = {"fields": None}
        if self.reopen is not None:
            reopen = self.reopen
            fields = {t: self.aliases.get(t) for t in self.expected}
            watch_only = tuple(w for w in self.watch if w not in fields)
            fields.update({w: None for w in watch_only})

            def read_reopened() -> Any:
                # One read for the written and the watched fields; the
                # watched-only fields are kept aside for the lens, so the
                # written-field judges see what they saw before.
                raw = reopen(fields)
                if isinstance(raw, ReopenedRecord):
                    shot["fields"] = {str(k): str(v) for k, v in raw.fields.items()}
                    return ReopenedRecord(
                        {k: v for k, v in raw.fields.items() if k not in watch_only},
                        raw.page_text,
                    )
                if isinstance(raw, Mapping):
                    shot["fields"] = {str(k): str(v) for k, v in raw.items()}
                    return {k: v for k, v in raw.items() if k not in watch_only}
                return raw

            surfaces.append(("reopened", read_reopened))
        subjects: list[Any] = []
        results: list[Any] = []
        for surface, read in surfaces:
            obs = observe(read)
            if isinstance(obs, Observed) and not isinstance(
                obs.value, (str, Mapping, ReopenedRecord)
            ):
                obs = Missing(f"{surface} read returned {type(obs.value).__name__}")

            def subject(name: str, surface: str = surface) -> Any:
                return Subject(
                    run_id=self.run_id, system=self.app, surface=surface, field=name
                )

            for name, value in self.expected.items():
                if not _fold(value) and surface != "reopened":
                    # An empty value can't be seen on a screen; a cleared
                    # field is checked on the reopened record. With no
                    # reopened record it stays unchecked, so the run stops.
                    if self.reopen is None:
                        subjects.append(subject(name))
                        results.append(
                            Result.not_checked(
                                subject(name), "a cleared field can't be seen"
                            )
                        )
                    continue

                def judge(
                    seen: object,
                    name: str = name,
                    value: str = value,
                    surface: str = surface,
                ) -> Any:
                    if isinstance(seen, ReopenedRecord):
                        seen = seen.fields
                    if isinstance(seen, Mapping):
                        # The read gave each field's own value: compare that one.
                        key = self._entries(seen).get(name)
                        if key is None:
                            return Status.NOT_CHECKED, "the field was not read"
                        if _fold(str(seen[key])) == _fold(value):
                            return Status.HELD, "field holds the value"
                        return Status.REFUTED, "field holds another value"
                    if not _fold(value):
                        return Status.NOT_CHECKED, "an empty value can't be seen"
                    if surface == "reopened":
                        # Page text can show the value somewhere else (a help
                        # footer, another record): not the field's own value.
                        return (
                            Status.NOT_CHECKED,
                            "the reopened record was read as page text, not "
                            "field by field",
                        )
                    # Each field needs its own showing: not inside a longer
                    # value (a record ID holding the name), one per field when
                    # two fields hold the same value, and on top of every
                    # showing the screen had before the save.
                    need = sum(_fold(v) == _fold(value) for v in self.expected.values())
                    others = (*self.expected.values(), *self.context)
                    had = _own_showings(value, self.baseline, others)
                    if _own_showings(value, str(seen), others) >= need + had:
                        return Status.HELD, "value shown"
                    return Status.REFUTED, "value not shown on its own"

                subjects.append(subject(name))
                results.append(Result.from_observation(subject(name), obs, judge))

            def no_error(seen: object, surface: str = surface) -> tuple[Any, str]:
                if isinstance(seen, ReopenedRecord):
                    # Use resolved field bindings so an expected value returned
                    # under its parameter alias (e.g. "Approval required") is
                    # recognized as that field rather than an extra error.
                    resolved = self._entries(seen.fields)
                    expected_by_key = {
                        rk: self.expected[fname] for fname, rk in resolved.items()
                    }
                    extra_fields = [
                        str(v)
                        for k, v in seen.fields.items()
                        if k not in expected_by_key
                        or _fold(str(v)) != _fold(expected_by_key[k])
                    ]
                    text = "\n".join([*extra_fields, seen.page_text])
                elif isinstance(seen, Mapping):
                    resolved = self._entries(seen)
                    expected_by_key = {
                        rk: self.expected[fname] for fname, rk in resolved.items()
                    }
                    text = "\n".join(
                        str(v)
                        for k, v in seen.items()
                        if k not in expected_by_key
                        or _fold(str(v)) != _fold(expected_by_key[k])
                    )
                else:
                    text = str(seen)
                if surface == "reopened":
                    lines: dict[str, int] = {}
                    found: list[str] = []
                    allowed_budget: dict[str, int] = {}
                    for raw in text.splitlines():
                        cleaned = _fold(raw)
                        if not cleaned:
                            continue
                        markers_on_line = _markers_in(cleaned, self.markers)
                        if markers_on_line:
                            digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
                            lines[digest] = lines.get(digest, 0) + 1
                            if lines[digest] > self.reopened_floor.get(digest, 0):
                                for marker in markers_on_line:
                                    if marker not in found:
                                        found.append(marker)
                            else:
                                for m, n in _marker_counts(
                                    cleaned, self.markers
                                ).items():
                                    allowed_budget[m] = allowed_budget.get(m, 0) + n
                    self.reopened_lines = lines
                    # Check full text across ALL adjacent line breaks BEFORE
                    # removing known label lines so "Not\nSaved (required)" is
                    # caught whenever full-text marker counts exceed what the
                    # matched floor lines alone account for.
                    full_counts = _marker_counts(text, self.markers)
                    for m, n in full_counts.items():
                        if n > allowed_budget.get(m, 0) and m not in found:
                            found.append(m)
                    if found:
                        return Status.REFUTED, "error text: " + ", ".join(found)
                    return Status.HELD, "no error text"
                counts = _marker_counts(text, self.markers)
                floor = _marker_counts(self.baseline, self.markers)
                found = [m for m, n in counts.items() if n > floor.get(m, 0)]
                if found:
                    return Status.REFUTED, "error text: " + ", ".join(found)
                return Status.HELD, "no error text"

            subjects.append(subject("error_text"))
            results.append(
                Result.from_observation(subject("error_text"), obs, no_error)
            )
        if all(s.field == "error_text" for s in subjects):
            # No typed value to look for: "no error text" alone proves nothing.
            nothing = Subject(run_id=self.run_id, system=self.app, field="typed_values")
            subjects.append(nothing)
            results.append(Result.not_checked(nothing, "no typed value to look for"))
        settled = settle(Obligations.fix(subjects, source="auto_compile"), results)
        self.passed = settled.passes
        self.refuted = bool(settled.refuted)
        problems = [
            f"{s.surface}:{s.field}" for s in (*settled.refuted, *settled.not_checked)
        ]
        self.reason = f"{len(settled.held)}/{settled.total} checks held" + (
            f"; failed: {', '.join(problems)}" if problems else ""
        )
        if self.passed and self.lens is not None:
            why = self.lens(shot["fields"])
            if why:
                # The written values landed, but the save changed a field it
                # didn't write: refuted, and held for a person.
                self.passed = False
                self.refuted = True
                self.reason += f"; {why}"
        # A screen that refutes the check doesn't show the record is absent:
        # the save may have landed wrong. Only PRESENT or UNKNOWN, so the settle
        # step can never call a refuted save safe to retry.
        return ReadBack.PRESENT if self.passed else ReadBack.UNKNOWN

    def _entries(self, seen: Mapping[str, Any]) -> dict[str, str]:
        """Which key of ``seen`` holds each checked field's own value.

        Each key of ``seen`` goes to at most one field. A field's own key
        counts. Its parameter name counts only when no checked field is
        named that and no other checked field has that parameter: an entry
        keyed ``email`` belongs to a field named ``email`` and can't also
        stand for ``#billing`` typed from parameter ``email``, and two
        fields typed from one parameter need an entry each.
        """
        out = {name: name for name in self.expected if name in seen}
        for name in self.expected:
            param = self.aliases.get(name)
            if name in out or param is None or param not in seen:
                continue
            if param in self.expected or param in out.values():
                continue
            sharing = [t for t in self.expected if self.aliases.get(t) == param]
            if sharing == [name]:
                out[name] = param
        return out


class _Recorder:
    """The driver an agent gets in Run 1: records every step, holds the save.

    It has no ``__getattr__``: the agent can't reach the raw page or driver
    through it, so it can't save around the held save. ``goto``, ``fill``,
    ``click`` and ``submit`` return None, so no page object or navigation
    response leaks out either. A click must be a save (held) or listed in
    ``safe_clicks`` with the page answering that it doesn't submit; any
    other click is refused, typed or not, because a script on the page can
    save from any element. A driver with no ``is_submit_control`` can't
    give that answer, so only its saves and ``submit`` work. Once the save is sent
    (``sealed``), every further step is refused, so the trace ends at it.
    """

    def __init__(
        self,
        driver: Any,
        on_submit: Callable[[str], None],
        *,
        commit_targets: tuple[str, ...] = (),
        safe_clicks: tuple[str, ...] = (),
    ) -> None:
        self._driver = driver
        self._on_submit = on_submit
        self._commit_targets = frozenset(commit_targets)
        self._safe_clicks = frozenset(safe_clicks)
        self.steps: list[ProgramStep] = []
        self.rejected = False
        self.sealed = False
        self.refusal: str | None = None

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(
            f"the recording driver has no {name!r}: an agent gets only goto, "
            "fill, click, submit and screen_text, so every save goes through "
            "the held save"
        )

    def _closed(self) -> None:
        if self.rejected:
            raise CommitRejected("the save was refused; the run is over")
        if self.sealed:
            self._refuse(
                "the agent acted after the save; that step was not run, so the "
                "trace ends at the save"
            )

    def _refuse(self, why: str) -> None:
        self.rejected = True
        self.refusal = why
        raise CommitRejected(why)

    def _role(self, target: str) -> bool:
        """What the page says the element is: True for a submit control,
        False for one that isn't. No probe, a probe that fails, or any other
        answer refuses the click: an ordinary click needs the page's word
        that it doesn't submit."""
        from openadapt_flow.verdict import Observed, observe

        probe = getattr(self._driver, "is_submit_control", None)
        if not callable(probe):
            self._refuse(
                f"this driver can't say whether {target} submits its form "
                "(no is_submit_control), so it was not clicked; name the save "
                "in commit_targets= or call driver.submit()"
            )
        answer = observe(lambda: probe(target))
        if isinstance(answer, Observed) and isinstance(answer.value, bool):
            return answer.value
        self._refuse(
            f"the role of {target} could not be read, so it may save; it was "
            "not clicked"
        )
        return False  # not reached

    def _is_save(self, target: str) -> bool:
        if target in self._commit_targets:
            return True
        # The page is asked even for a click listed in safe_clicks: the
        # element may submit its form now, whatever the list says.
        if target not in self._safe_clicks:
            # Neither a save nor listed: refused before the page is asked,
            # unless the page says it is a save control (held).
            probe = getattr(self._driver, "is_submit_control", None)
            if not callable(probe):
                return False
        role = self._role(target)
        if role and target in self._safe_clicks:
            self._refuse(
                f"{target} is listed in safe_clicks but the page reports it "
                "submits its form; it was not clicked"
            )
        return role

    def goto(self, url: str) -> None:
        self._closed()
        self._driver.goto(url)
        self.steps.append(ProgramStep("goto", str(url)))

    def fill(self, target: str, value: str) -> None:
        self._closed()
        self._driver.fill(target, value)
        self.steps.append(ProgramStep("fill", str(target), value=str(value)))

    def click(self, target: str) -> None:
        self._closed()
        target = str(target)
        if self._is_save(target):
            self.submit(target)
            return
        if target not in self._safe_clicks:
            self._refuse(
                f"click {target} might save outside the held save; name the "
                "save control in commit_targets=, list clicks that never save "
                "in safe_clicks=, or call driver.submit()"
            )
        _plain_click(self._driver, target)
        self.steps.append(ProgramStep("click", target))

    def submit(self, target: str) -> None:
        self._closed()
        self._on_submit(str(target))

    def screen_text(self) -> str:
        return str(self._driver.screen_text())


# ---------------------------------------------------------------------------
# the compiler
# ---------------------------------------------------------------------------


@dataclass
class AutoCompiler:
    """Run 1 with the agent, compile, then Run 2..N with no agent.

    ``agent`` is either a callable ``agent(driver, params)`` (a Playwright
    script, a Browser Use wrapper) or a step agent with
    ``act(observation, task, history)`` returning actions like
    ``{"type": "fill", "target": "#name", "value": "Ada"}``; types are
    ``goto``, ``fill``, ``click``, ``submit`` and ``done``. Each ``act`` call is
    one agent call; a plain callable counts as one.

    ``require_reopen`` (default True) means ``VERIFIED`` needs the reopened
    record; ``commit_targets`` and ``safe_clicks`` say which clicks are saves
    and which never save; ``constants`` lists fill selectors whose typed value
    is the same on every run; ``on_drift_repair`` may propose a selector for
    a renamed field, and ``repair_labels`` lists the words it may read on
    the masked page besides form-control words. The module docstring
    explains each.

    ``watch_fields`` lists selectors of fields on the record that the run
    must leave as they were. Each is read on the reopened record before
    anything is typed and again in the post-save read-back
    (``openadapt.write_lens``), before the save is settled: a watched field
    the run didn't write that changed, or that can't be read again, stops
    the run as refuted and keeps the record held for a person instead of
    marking it done. A driver that can't reopen the record can't watch
    fields, so the run stops before anything is typed.
    """

    agent: Any
    workflow_id: str
    app: str = "app"
    cache_dir: str | Path = Path(".openadapt") / "auto_compile"
    key: tuple[str, ...] | None = None
    on_before_commit: Callable[[StagedCard], bool] | None = None
    signing_key: Any = None
    error_markers: tuple[str, ...] = DEFAULT_ERROR_MARKERS
    max_agent_steps: int = 50
    lease: Any = None
    lease_ttl_s: float = 60.0
    lease_wait_s: float = 30.0
    lease_poll_s: float = 0.25
    settle_options: Mapping[str, Any] = field(default_factory=dict)
    require_reopen: bool = True
    commit_targets: tuple[str, ...] = ()
    safe_clicks: tuple[str, ...] = ()
    on_drift_repair: Callable[[str, str], str | None] | None = None
    constants: tuple[str, ...] = ()
    repair_labels: tuple[str, ...] = ()
    reusable_targets: tuple[str, ...] = ()
    watch_fields: tuple[str, ...] = ()
    _key: list[Any] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.workflow_id.strip():
            raise ValueError("workflow_id must not be empty")
        self.cache_dir = Path(self.cache_dir).expanduser()
        # The same three ways as wrap(): None uses this computer's
        # `openadapt trust init` key when there is one (looked up before the
        # first run touches the form), False never signs, anything else is
        # loaded now so a bad key fails here and not after a save.
        if self.signing_key is not None and self.signing_key is not False:
            from openadapt.wrap_sdk import _load_signing_key

            self._key.append(_load_signing_key(self.signing_key))
        elif self.signing_key is False:
            self._key.append(None)
        for name in (
            "commit_targets",
            "safe_clicks",
            "constants",
            "repair_labels",
            "reusable_targets",
            "watch_fields",
        ):
            value = getattr(self, name)
            if isinstance(value, str):
                raise TypeError(f"{name} must be a tuple of selectors, not a string")
            setattr(self, name, tuple(str(t) for t in value))
        both = set(self.commit_targets) & set(self.safe_clicks)
        if both:
            raise ValueError(f"in both commit_targets and safe_clicks: {sorted(both)}")

    def _receipt_key(self) -> Any:
        if not self._key:
            from openadapt.wrap_sdk import _default_signing_key

            self._key.append(_default_signing_key())
        return self._key[0]

    # -- storage ------------------------------------------------------------
    @property
    def program_path(self) -> Path:
        name = hashlib.sha256(f"{self.app}\n{self.workflow_id}".encode()).hexdigest()
        return Path(self.cache_dir) / "programs" / f"{name[:32]}.json"

    def load_program(self) -> CompiledProgram | None:
        """The cached program, or None. A damaged or changed file raises."""
        path = self.program_path
        if not path.is_file():
            return None
        return CompiledProgram.from_json(json.loads(path.read_text("utf-8")))

    def _save_program(
        self, program: CompiledProgram, *, replacing: CompiledProgram | None = None
    ) -> Path | None:
        """Write ``program`` atomically, under the lock. With ``replacing``,
        write only if the file still holds that program; without it (a cold
        run publishing), only if there is no file yet. Either way another
        worker's newer program, a repair say, is never overwritten."""
        path = self.program_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with _file_lock(path.with_suffix(".lock")):
                if replacing is None:
                    if path.exists():
                        return None
                else:
                    try:
                        current = self.load_program()
                    except (OSError, ValueError, KeyError, TypeError):
                        return None
                    if current is None or current.sha256 != replacing.sha256:
                        return None
                fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(program.to_json(), fh, indent=2, sort_keys=True)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(tmp, path)
                except BaseException:
                    with suppress(OSError):
                        os.unlink(tmp)
                    raise
        except OSError:
            # A lock held past its wait (TimeoutError is an OSError) or a
            # failed write: the save already happened, so the run still
            # returns its receipt, with the program not stored.
            return None
        return path

    def _lease(self) -> Any:
        if self.lease is not None:
            return self.lease
        # One worker id per run: two runs in one process must not share a claim.
        url = os.environ.get("OPENADAPT_LEASE_URL", "").strip()
        if url:
            # The HMAC key comes from OPENADAPT_LEASE_HMAC_KEY; without it the
            # constructor raises LeaseConfigurationError and the run stops.
            return RemoteWorkLease(
                url,
                api_key=os.environ.get("OPENADAPT_API_KEY") or None,
                worker_id=f"{os.getpid()}-{uuid.uuid4().hex[:12]}",
                ttl_s=self.lease_ttl_s,
            )
        return SharedWorkLease(
            Path(self.cache_dir) / "lease.sqlite3",
            worker_id=f"{os.getpid()}-{uuid.uuid4().hex[:12]}",
            ttl_s=self.lease_ttl_s,
        )

    def _settler(self, check: _ScreenCheck, driver: Any) -> BoundedSettleAndReconcile:
        options = {"initial_delay_s": 0.5, "max_polls": 4, "budget_s": 15.0}
        options.update(self.settle_options)
        return BoundedSettleAndReconcile(
            read_back=lambda: check.read(driver.screen_text),
            check_before_submit=False,
            **options,
        )

    # -- entry point --------------------------------------------------------
    def run(self, driver: Any, params: Mapping[str, Any]) -> AutoRunResult:
        """Run 2..N when a program is cached for this workflow, else Run 1."""
        try:
            import openadapt_flow.verdict  # noqa: F401
        except ImportError as exc:
            raise ImportError(
                "auto_compile checks saves with openadapt-flow's verdict kernel. "
                "Install with: pip install 'openadapt-flow>=4.2' (Python 3.11 to 3.14; "
                "3.11 to 3.13 on an Intel Mac)"
            ) from exc
        self._receipt_key()  # before the form, so a key problem changes nothing
        params = dict(params)
        try:
            program = self.load_program()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key="",
                reason=f"cached program can't be used: {exc}",
                params=params,
            )
        if program is None:
            return self._cold(driver, params)
        return self._warm(driver, params, program)

    # -- lease --------------------------------------------------------------
    def _claim(self, lease: Any, item_key: str) -> LeaseClaim:
        claim = lease.claim(self.app, item_key)
        # Another worker holds the record, maybe with its save in flight. Wait
        # for it to end: a commit means skip, a release means ours to do. A
        # save left uncertain by a worker that died keeps it held until a
        # person resolves it, so the wait runs out and this run stops.
        if claim.decision in (ClaimDecision.WAIT, ClaimDecision.HELD_UNCERTAIN):
            lease.wait(
                self.app,
                item_key,
                timeout_s=self.lease_wait_s,
                poll_s=self.lease_poll_s,
            )
            claim = lease.claim(self.app, item_key)
        return claim

    def _cannot_reopen(
        self,
        mode: str,
        item_key: str,
        params: Mapping[str, Any],
        program: CompiledProgram | None = None,
        detail: str = "",
    ) -> AutoRunResult:
        extra = f" ({detail})" if detail else ""
        return self._result(
            AutoRunOutcome.STOPPED,
            mode,
            item_key=item_key,
            reason=(
                f"this driver can't reopen the saved record{extra}, and a success screen "
                "alone can't show a value the store dropped; give the driver "
                "reopen_text (PlaywrightDriver(page, reopen_url=...), on a page "
                "made with browser.new_context().new_page() so it can open a "
                "second tab) or pass require_reopen=False; nothing was done"
            ),
            params=params,
            program=program,
        )

    def _no_lease(
        self, exc: Exception, mode: str, item_key: str, params: Mapping[str, Any]
    ) -> AutoRunResult:
        return self._result(
            AutoRunOutcome.STOPPED,
            mode,
            item_key=item_key,
            reason=f"the work lease could not be reached ({exc}); nothing was done",
            params=params,
        )

    def _not_granted(
        self, claim: LeaseClaim, mode: str, item_key: str, params: Mapping[str, Any]
    ) -> AutoRunResult:
        if claim.decision is ClaimDecision.SKIP_COMMITTED:
            return self._result(
                AutoRunOutcome.DUPLICATE_SKIPPED,
                mode,
                item_key=item_key,
                reason="this record was already saved; nothing was done",
                params=params,
            )
        holder = claim.record.holder if claim.record is not None else "?"
        return self._result(
            AutoRunOutcome.STOPPED,
            mode,
            item_key=item_key,
            reason=f"record is held by {holder} ({claim.decision.value}); nothing was done",
            params=params,
        )

    # -- Run 1 --------------------------------------------------------------
    def _cold(self, driver: Any, params: dict[str, Any]) -> AutoRunResult:
        from openadapt_flow.verdict import Errored, Observed, observe

        try:
            key_fields = _key_fields(params, self.key)
            item_key = canonical_item_key(*(params[k] for k in key_fields))
        except (KeyError, ValueError) as exc:
            return self._result(
                AutoRunOutcome.STOPPED,
                "cold",
                item_key="",
                reason=str(exc),
                params=params,
            )
        try:
            lease = self._lease()
            claim = self._claim(lease, item_key)
        except LeaseUnavailable as exc:
            return self._no_lease(exc, "cold", item_key, params)
        if not claim.granted:
            return self._not_granted(claim, "cold", item_key, params)
        reopen, reopen_detail = _reopener(driver, params)
        if self.require_reopen and reopen is None:
            _quietly(lambda: lease.release(claim, note="cannot_reopen"))
            return self._cannot_reopen("cold", item_key, params, detail=reopen_detail)
        lens_before, lens_why = self._lens_before(reopen)
        if lens_why:
            _quietly(lambda: lease.release(claim, note="watch_fields_unreadable"))
            return self._result(
                AutoRunOutcome.STOPPED,
                "cold",
                item_key=item_key,
                reason=f"{lens_why}; nothing was done",
                params=params,
            )

        run_id = uuid.uuid4().hex
        state: dict[str, Any] = {}
        recorder: _Recorder

        def on_submit(target: str) -> None:
            if "check" in state:
                recorder.rejected = True
                raise CommitRejected("a second save in one run is not compiled")
            if any(s.op == "click" and s.target == target for s in recorder.steps):
                # The control now named as the save was already clicked as a
                # plain step, so it may have saved once already.
                state["clicked_before"] = True
                recorder._refuse(
                    f"{target} was already clicked as a step before the save; "
                    "it may have saved, so the record is held for a person"
                )
            fields = {s.target: s.value or "" for s in recorder.steps if s.op == "fill"}
            # Destination-level overwrite check: if any field was filled with a
            # parameter's value and later overwritten to a different value,
            # refuse before Save (do not let another field cancel it out).
            overwritten_vals = {
                (s.value or "")
                for s in recorder.steps
                if s.op == "fill" and fields.get(s.target) != (s.value or "")
            }
            lost = sorted(k for k, v in params.items() if str(v) in overwritten_vals)
            if lost:
                # Typed, then overwritten in the same field: the save would
                # drop that value and no check would look for it.
                recorder._refuse(
                    f"the value of {', '.join(lost)} was typed and then "
                    "overwritten, so the save would drop it"
                )
            card = StagedCard(
                workflow_id=self.workflow_id,
                app=self.app,
                item_key=item_key,
                commit_target=target,
                fields=fields,
                params=dict(params),
                steps=tuple(recorder.steps),
            )
            hook = self.on_before_commit
            if hook is not None and hook(card) is not True:
                recorder.rejected = True
                raise CommitRejected("on_before_commit refused the save")
            before = observe(driver.screen_text)
            if not isinstance(before, Observed) or not isinstance(before.value, str):
                recorder.rejected = True
                raise CommitRejected("the screen could not be read before the save")
            aliases = {}
            for selector, typed in fields.items():
                sources = [k for k, v in params.items() if str(v) == typed]
                if len(sources) == 1:
                    aliases[selector] = sources[0]
            check = _ScreenCheck(
                app=self.app,
                run_id=run_id,
                # An empty value is checked too: on the reopened record its
                # field must be empty.
                expected=dict(fields),
                markers=self.error_markers,
                reopen=reopen,
                context=tuple(str(v) for v in params.values()),
                aliases=aliases,
                baseline=before.value,
                reopened_floor=_error_lines(before.value, self.error_markers)[0],
                watch=self.watch_fields,
                lens=self._lens_hook(reopen, lens_before, fields),
            )
            state["check"] = check
            state["commit_target"] = target
            recorder.sealed = True

            def send() -> Any:
                # Recorded before the click, so a lease call that fails after
                # it can't make the receipt say nothing was sent.
                state["dispatched"] = True
                return driver.click(target)

            state["settle"] = self._settler(check, driver).run(
                send,
                app=self.app,
                item_key=item_key,
                lease=lease,
                claim=claim,
            )

        recorder = _Recorder(
            driver,
            on_submit,
            commit_targets=self.commit_targets,
            safe_clicks=self.safe_clicks,
        )
        calls = {"n": 0}
        with lease.keep_alive(claim):
            outcome = observe(lambda: self._drive_agent(recorder, params, calls))
        settled: SettleResult | None = state.get("settle")
        if settled is None and (state.get("clicked_before") or state.get("dispatched")):
            # A save may have reached the app but its outcome is unknown: the
            # plain click on the save control, or a held save whose settle
            # step failed (a lease answer cut off, say). Keep the record held.
            _quietly(
                lambda: lease.mark_uncertain(
                    claim,
                    note="save_clicked_as_step"
                    if state.get("clicked_before")
                    else "settle_failed",
                )
            )
            why = (
                f"{recorder.refusal}; the save was not sent again"
                if state.get("clicked_before")
                else (
                    "the save was sent but its outcome could not be settled ("
                    + (
                        f"{outcome.exc_type}: {outcome.reason}"
                        if isinstance(outcome, Errored)
                        else "no settle result"
                    )
                    + "); the record is held for a person"
                )
            )
            return self._result(
                AutoRunOutcome.STOPPED,
                "cold",
                item_key=item_key,
                reason=why,
                params=params,
                agent_calls=calls["n"],
                submits=1,
            )
        if settled is None:
            _quietly(lambda: lease.release(claim, note="run1_no_save"))
            if recorder.refusal:
                reason = f"{recorder.refusal}; nothing was sent"
            elif recorder.rejected:
                reason = "the save was refused before it was sent"
            elif isinstance(outcome, Errored):
                reason = (
                    f"agent stopped before a save: {outcome.exc_type}: {outcome.reason}"
                )
            else:
                reason = "agent finished without a save"
            return self._result(
                AutoRunOutcome.STOPPED,
                "cold",
                item_key=item_key,
                reason=reason,
                params=params,
                agent_calls=calls["n"],
            )
        check = state["check"]
        if not self._confirmed(settled, check):
            return self._unconfirmed(
                settled, check, "cold", item_key, params, agent_calls=calls["n"]
            )
        if recorder.rejected or isinstance(outcome, Errored):
            # The save landed and was checked, but the agent tried more after
            # it (a second save, another step, an error). Those steps were not
            # run; don't compile a trace that isn't one save.
            why = (
                recorder.refusal or "a second save was refused"
                if recorder.rejected
                else outcome.reason
            )
            return self._result(
                AutoRunOutcome.VERIFIED,
                "cold",
                item_key=item_key,
                reason=f"saved and checked ({check.reason}); not compiled: {why}",
                params=params,
                agent_calls=calls["n"],
                submits=settled.submits,
                checked_how=check.checked_how,
                settle=settled,
            )
        program, why_not = self._compile(
            recorder.steps, state["commit_target"], params, key_fields, check
        )
        path = self._save_program(program) if program is not None else None
        if program is not None and path is None:
            program, why_not = (
                None,
                (
                    "the program file was not written (another worker published "
                    "one first, its lock was held, or a write error)"
                ),
            )
        return self._result(
            AutoRunOutcome.VERIFIED,
            "cold",
            item_key=item_key,
            reason=f"saved and checked ({check.reason}); "
            + ("compiled" if program is not None else f"not compiled: {why_not}"),
            params=params,
            agent_calls=calls["n"],
            submits=settled.submits,
            checked_how=check.checked_how,
            settle=settled,
            compiled=program is not None,
            program=program,
            program_path=path,
        )

    def _drive_agent(
        self, recorder: _Recorder, params: dict[str, Any], calls: dict[str, int]
    ) -> None:
        act = getattr(self.agent, "act", None)
        if not callable(act):
            calls["n"] += 1
            self.agent(recorder, dict(params))
            return
        task = {
            "workflow_id": self.workflow_id,
            "app": self.app,
            "params": dict(params),
        }
        history: list[Any] = []
        for step in range(self.max_agent_steps):
            observation = {"screen_text": recorder.screen_text(), "step": step}
            calls["n"] += 1
            action = act(observation, task, list(history))
            kind = str(_action_field(action, "type", "action") or "").lower()
            if kind in _TERMINAL_ACTION_TYPES:
                return
            target = _action_field(action, "target", "selector", "url")
            if target is None:
                raise ValueError(f"action {kind!r} has no target")
            if kind in ("goto", "navigate"):
                recorder.goto(str(target))
            elif kind in ("fill", "type"):
                recorder.fill(
                    str(target), str(_action_field(action, "value", "text") or "")
                )
            elif kind == "submit" or (
                kind == "click" and _action_field(action, "commit")
            ):
                recorder.submit(str(target))
            elif kind == "click":
                recorder.click(str(target))
            else:
                raise ValueError(f"unknown action type {kind!r}")
            history.append(action)
        raise RuntimeError(f"agent did not finish in {self.max_agent_steps} steps")

    def _compile(
        self,
        steps: list[ProgramStep],
        commit_target: str,
        params: Mapping[str, Any],
        key_fields: tuple[str, ...],
        check: _ScreenCheck,
    ) -> tuple[CompiledProgram | None, str]:
        """The program for a verified trace, or ``(None, why not)``.

        Every typed value must come from exactly one parameter, or its field
        must be listed in ``constants``; otherwise Run 2 would type Run 1's
        data. Every parameter must be typed somewhere unless it names the
        record, or Run 2 would ignore its value. A ``goto`` URL or selector,
        the save selector included, that holds a parameter value would act
        on Run 1's record, so it is not compiled.
        """
        values = {k: str(v) for k, v in params.items()}
        reusable: set[str] = set()
        inside, waived = _held_values(
            commit_target, values, key_fields, self.reusable_targets
        )
        if waived:
            reusable.add(commit_target)
        if inside:
            return None, (
                f"the save selector holds the value of {', '.join(inside)}, so "
                "Run 2 would save through Run 1's record (list it in "
                "reusable_targets when it is the same for every record)"
            )
        saves = {commit_target, *self.commit_targets}
        for step in steps:
            if step.op == "click" and step.target in saves:
                return None, (
                    f"the trace clicks the save control {step.target} as a step; "
                    "replaying it would save twice"
                )
        out: list[ProgramStep] = []
        bound: set[str] = set()
        bound_target: dict[str, str] = {}
        # Only a field's last fill reaches the save: a parameter typed into a
        # field that a later fill overwrites is not bound by it.
        last = {s.target: i for i, s in enumerate(steps) if s.op == "fill"}
        for index, step in enumerate(steps):
            # A target that holds a parameter value (``/records/row_101``,
            # ``#row-101 .edit``, ``#saveQ`` for record ``Q``) points at Run
            # 1's record; Run 2 would open or change that record, so the
            # trace is not compiled. A target the caller declared the same
            # for every record may hold a short record value as a piece.
            inside, waived = _held_values(
                step.target, values, key_fields, self.reusable_targets
            )
            if waived:
                reusable.add(step.target)
            if inside:
                where = "goto address" if step.op == "goto" else "selector"
                return None, (
                    f"a {where} holds the value of {', '.join(inside)}, so "
                    "Run 2 would open Run 1's record (list it in "
                    "reusable_targets when it is the same for every record)"
                )
            if step.op != "fill":
                out.append(step)
                continue
            value = step.value or ""
            if step.target in self.constants:
                # Declared the same on every run: never bound to a parameter
                # that happened to hold the same value on Run 1.
                out.append(
                    ProgramStep("fill", step.target, value=value, field=step.target)
                )
                continue
            sources = sorted(k for k, v in values.items() if v == value)
            if len(sources) > 1:
                return None, (
                    f"the value typed into {step.target} matches several "
                    f"parameters ({', '.join(sources)})"
                )
            if sources:
                param = sources[0]
                if last[step.target] == index:
                    if (
                        not _fold(value)
                        and param in bound_target
                        and bound_target[param] != step.target
                    ):
                        return None, (
                            f"empty parameter {param} matched multiple cleared fields "
                            f"({bound_target[param]} and {step.target}), so Run 2 "
                            "would type it into both; list cleared fields in constants="
                        )
                    bound.add(param)
                    bound_target[param] = step.target
                out.append(
                    ProgramStep("fill", step.target, param=param, field=step.target)
                )
                continue
            inside = sorted(
                k for k, v in values.items() if _fold(v) and _shows(v, value)
            )
            return None, (
                f"the value typed into {step.target} is "
                + (
                    f"built from {', '.join(inside)} but is not equal to it"
                    if inside
                    else "no parameter"
                )
                + "; pass it as its own parameter, or list the field in "
                "constants= when it is the same on every run"
            )
        # A parameter that names the record may go untyped (it can be the
        # reopened record's address), but only one declared in key= or with
        # an id-like name, and never an empty one: when every parameter is a
        # key field only because none looks like an id, an untyped one would
        # be dropped on every later run.
        exempt = set(self.key) if self.key is not None else set(_idish(values))
        unused = sorted(
            k
            for k in values
            if k not in bound and not (k in exempt and _fold(values[k]))
        )
        if unused:
            return None, (
                f"parameter(s) {', '.join(unused)} were not typed into any field "
                "(an empty value can't show which field it belongs to), so Run 2 "
                "would ignore them"
            )
        trace = [s.to_json() for s in steps] + [
            {"op": "submit", "target": commit_target}
        ]
        program = CompiledProgram(
            workflow_id=self.workflow_id,
            app=self.app,
            steps=tuple(out),
            commit_target=commit_target,
            params=tuple(sorted(params)),
            item_key_fields=key_fields,
            error_markers=check.markers,
            check_reopened=check.reopen is not None,
            source_trace_sha256=_sha256(trace),
            reopened_error_lines=dict(check.reopened_lines),
            reusable_targets=tuple(sorted(reusable)),
        )
        return program, ""

    # -- Run 2..N -----------------------------------------------------------
    def _warm(
        self, driver: Any, params: dict[str, Any], program: CompiledProgram
    ) -> AutoRunResult:
        from openadapt_flow.verdict import Errored, Observed, observe

        if set(params) != set(program.params):
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key="",
                reason=(
                    f"params {sorted(params)} don't match the program's "
                    f"{list(program.params)}; nothing was done"
                ),
                params=params,
                program=program,
            )
        try:
            item_key = program.item_key(params)
        except ValueError as exc:
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key="",
                reason=str(exc),
                params=params,
                program=program,
            )
        stale = self._stale(program, params)
        if stale:
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key=item_key,
                reason=f"{stale}; nothing was done",
                params=params,
                program=program,
            )
        if any(
            s.op == "click" and s.target == program.commit_target for s in program.steps
        ):
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key=item_key,
                reason="the program clicks its save control as a step; nothing was done",
                params=params,
                program=program,
            )
        try:
            lease = self._lease()
            claim = self._claim(lease, item_key)
        except LeaseUnavailable as exc:
            return self._no_lease(exc, "warm", item_key, params)
        if not claim.granted:
            return self._not_granted(claim, "warm", item_key, params)
        reopen, reopen_detail = _reopener(driver, params)
        if (self.require_reopen or program.check_reopened) and reopen is None:
            _quietly(lambda: lease.release(claim, note="cannot_reopen"))
            return self._cannot_reopen(
                "warm", item_key, params, program, detail=reopen_detail
            )
        lens_before, lens_why = self._lens_before(reopen)
        if lens_why:
            _quietly(lambda: lease.release(claim, note="watch_fields_unreadable"))
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key=item_key,
                reason=f"{lens_why}; nothing was done",
                params=params,
                program=program,
            )

        steps = list(program.steps)
        repaired: list[tuple[str, str]] = []
        for index, step in enumerate(steps):
            if step.op == "goto" and not callable(getattr(driver, "goto", None)):
                _quietly(lambda: lease.release(claim, note="driver_has_no_goto"))
                return self._result(
                    AutoRunOutcome.STOPPED,
                    "warm",
                    item_key=item_key,
                    reason=f"step {index}: this driver can't open the address",
                    params=params,
                    program=program,
                )
            done = self._replay_step(driver, step, params, program)
            note = ""
            # Only fills are repaired: a new click target could be a save
            # control and save outside the lease.
            if isinstance(done, Errored) and not repaired and step.op == "fill":
                proposed, note = self._repair(driver, step.target, params, program)
                taken = {
                    t
                    for i, s in enumerate(steps)
                    if i != index
                    for t in (s.target, s.identity)
                }
                if proposed is not None and proposed in taken:
                    note = "; drift repair proposed a selector another step uses"
                    proposed = None
                if proposed is not None:
                    fixed = dataclasses.replace(
                        step, target=proposed, field=step.identity
                    )
                    done = self._replay_step(driver, fixed, params, program)
                    if isinstance(done, Errored):
                        note = f"; repair {proposed} failed too"
                    else:
                        repaired.append((step.target, proposed))
                        steps[index] = fixed
            if isinstance(done, Errored):
                _quietly(lambda: lease.release(claim, note="step_failed_before_save"))
                return self._result(
                    AutoRunOutcome.STOPPED,
                    "warm",
                    item_key=item_key,
                    reason=(
                        f"step {index} ({step.op} {step.target}) failed: "
                        f"{done.exc_type}: {done.reason}{note}; nothing was saved"
                    ),
                    params=params,
                    program=program,
                )

        # What this run must show comes from this run's values: a field left
        # empty on Run 1 is checked as soon as a later run types into it, and
        # a field this run clears must be empty in the reopened record. Each
        # field is checked under its Run 1 selector, so a repair that typed
        # into another field can't vouch for itself.
        expected = {
            s.identity: str(params[s.param]) if s.param else (s.value or "")
            for s in steps
            if s.op == "fill"
        }
        before = observe(driver.screen_text)
        if not isinstance(before, Observed) or not isinstance(before.value, str):
            _quietly(lambda: lease.release(claim, note="screen_unreadable"))
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key=item_key,
                reason="the screen could not be read before the save; nothing was saved",
                params=params,
                program=program,
            )
        check = _ScreenCheck(
            app=self.app,
            run_id=uuid.uuid4().hex,
            expected=expected,
            markers=program.error_markers,
            reopen=reopen,
            context=tuple(str(v) for v in params.values()),
            aliases={s.identity: s.param for s in steps if s.op == "fill" and s.param},
            baseline=before.value,
            reopened_floor=program.reopened_error_lines,
            watch=self.watch_fields,
            lens=self._lens_hook(reopen, lens_before, expected),
        )
        sent: dict[str, bool] = {}

        def send() -> Any:
            sent["dispatched"] = True
            return driver.click(program.commit_target)

        ran = _quietly(
            lambda: self._settler(check, driver).run(
                send,
                app=self.app,
                item_key=item_key,
                lease=lease,
                claim=claim,
            )
        )
        if isinstance(ran, Errored):
            # The settle step failed (a lease answer cut off, say). If the
            # save was clicked, its outcome is unknown: keep the record held.
            if sent:
                _quietly(lambda: lease.mark_uncertain(claim, note="settle_failed"))
            else:
                _quietly(lambda: lease.release(claim, note="settle_failed"))
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key=item_key,
                reason=(
                    f"the save step failed: {ran.exc_type}: {ran.reason}; "
                    + (
                        "the save was sent, so the record is held for a person"
                        if sent
                        else "nothing was saved"
                    )
                ),
                params=params,
                submits=1 if sent else 0,
                program=program,
            )
        settled: SettleResult = ran.value
        if not self._confirmed(settled, check):
            # A repaired selector that didn't verify is never kept.
            return self._unconfirmed(
                settled, check, "warm", item_key, params, program=program
            )
        used = program
        path: Path | None = self.program_path
        reason = f"replayed with no agent; {check.reason}"
        if repaired:
            used = dataclasses.replace(
                program, steps=tuple(steps), check_reopened=reopen is not None
            )
            path = self._save_program(used, replacing=program)
            changes = ", ".join(f"{old} -> {new}" for old, new in repaired)
            reason += f"; repaired {changes}; " + (
                "program updated"
                if path is not None
                else "program not updated: the file changed during the run or "
                "could not be written"
            )
        return self._result(
            AutoRunOutcome.VERIFIED,
            "warm",
            item_key=item_key,
            reason=reason,
            params=params,
            submits=settled.submits,
            checked_how=check.checked_how,
            settle=settled,
            program=used,
            program_path=path,
            repaired=tuple(repaired),
        )

    def _replay_step(
        self,
        driver: Any,
        step: ProgramStep,
        params: Mapping[str, Any],
        program: CompiledProgram,
    ) -> Any:
        from openadapt_flow.verdict import Observed, observe

        if step.op == "goto":
            return observe(lambda: driver.goto(step.target))
        if step.op == "fill":
            value = str(params[step.param]) if step.param else (step.value or "")
            return observe(lambda: driver.fill(step.target, value))

        def refuse(why: str) -> Any:
            def stop() -> None:
                raise RuntimeError(why)

            return observe(stop)

        # A recorded click is checked again before it is sent, against this
        # compiler's lists and the page as it is now: the list may have
        # changed, or the element may now save the form.
        if step.op != "click":
            return refuse(f"unknown step {step.op!r}; it was not run")
        if step.target == program.commit_target or step.target in self.commit_targets:
            return refuse(f"{step.target} is a save control; it is never a step")
        if step.target not in self.safe_clicks:
            return refuse(
                f"{step.target} is not in safe_clicks now, so nothing says it "
                "never saves; it was not clicked"
            )
        probe = getattr(driver, "is_submit_control", None)
        if not callable(probe):
            return refuse(
                f"this driver can't say whether {step.target} submits its form "
                "(no is_submit_control); it was not clicked"
            )
        role = observe(lambda: probe(step.target))
        if not isinstance(role, Observed) or role.value is not False:
            return refuse(
                f"{step.target} now submits its form, or its role could not "
                "be read; it was not clicked"
            )
        return observe(lambda: _plain_click(driver, step.target))

    def _stale(self, program: CompiledProgram, params: Mapping[str, Any]) -> str:
        """Why ``program`` can't be replayed with ``params`` under this
        compiler's rules, or "" when it can.

        The program is checked again before every replay, the same way it was
        checked when compiled: each parameter is typed into a field, or names
        the record (``key=``, or an id-like name when no key is given) and is
        not empty, the save selector holds no value of this run, and every
        target compiled only because ``reusable_targets`` listed it is still
        listed.
        """
        # Only a field's last fill reaches the save.
        last = {s.identity: s for s in program.steps if s.op == "fill"}
        bound = {s.param for s in last.values() if s.param}
        exempt = set(self.key) if self.key is not None else set(_idish(params))
        exempt &= set(program.item_key_fields)
        unused = sorted(
            k
            for k in params
            if k not in bound and not (k in exempt and _fold(str(params[k])))
        )
        if unused:
            return (
                f"the program types no field for {', '.join(unused)}, so this run "
                "would ignore them"
            )
        dropped = sorted(set(program.reusable_targets) - set(self.reusable_targets))
        if dropped:
            return (
                f"the program was compiled with {', '.join(dropped)} in "
                "reusable_targets, and it is not in reusable_targets now"
            )
        inside, _waived = _held_values(
            program.commit_target,
            {k: str(v) for k, v in params.items()},
            program.item_key_fields,
            self.reusable_targets,
        )
        if inside:
            return f"the program's save selector holds the value of {', '.join(inside)}"
        return ""

    def _repair(
        self,
        driver: Any,
        failed: str,
        params: Mapping[str, Any],
        program: CompiledProgram,
    ) -> tuple[str | None, str]:
        """Ask ``on_drift_repair`` for a new selector, showing it only the
        masked page. Returns ``(selector or None, note for the reason)``."""
        from openadapt_flow.verdict import Observed, observe

        hook = self.on_drift_repair
        if hook is None:
            return None, ""
        dom = getattr(driver, "dom", None)
        if not callable(dom):
            return None, "; no drift repair: the driver can't read the page"
        page = observe(dom)
        if not isinstance(page, Observed) or not isinstance(page.value, str):
            return None, "; no drift repair: the page could not be read"
        raw = [*params.values(), *(s.value for s in program.steps if s.value)]
        # Only the caller's own field words stay readable. Words of recorded
        # selectors and addresses can hold a record's data, so they are masked.
        mask = _RepairMask(raw, self.repair_labels)
        try:
            twin = mask.html(page.value)
            masked_failed = mask.selector_text(failed)
            mask.check(masked_failed)
        except ValueError as exc:
            return None, f"; no drift repair: {exc}"
        answer = observe(lambda: hook(twin, masked_failed))
        if not isinstance(answer, Observed) or not isinstance(answer.value, str):
            return None, "; drift repair proposed no selector"
        proposed = mask.unmask(answer.value.strip())
        if not proposed or proposed == failed:
            return None, "; drift repair proposed no new selector"
        # The same record check the compiler runs on every selector.
        ids = {str(params[k]) for k in program.item_key_fields if k in params}
        if any(
            _holds(proposed, str(v), record=str(v) in ids) for v in raw if _fold(str(v))
        ):
            return None, "; drift repair proposed a selector that names a typed value"
        if proposed == program.commit_target or proposed in self.commit_targets:
            return None, "; drift repair proposed the save control"
        probe = getattr(driver, "is_submit_control", None)
        if callable(probe):
            role = observe(lambda: probe(proposed))
            if isinstance(role, Observed) and role.value is not False:
                return None, "; drift repair proposed a control that submits the form"
        return proposed, ""

    # -- watched fields -------------------------------------------------------
    def _read_watched(
        self, reopen: Callable[[Mapping[str, str | None]], Any]
    ) -> dict[str, str] | None:
        from openadapt_flow.verdict import Observed, observe

        seen = observe(lambda: reopen({t: None for t in self.watch_fields}))
        if not isinstance(seen, Observed):
            return None
        value = seen.value
        if isinstance(value, ReopenedRecord):
            value = value.fields
        if not isinstance(value, Mapping):
            return None
        return {str(k): str(v) for k, v in value.items()}

    def _lens_before(
        self, reopen: Callable[[Mapping[str, str | None]], Any] | None
    ) -> tuple[LensSnapshot | None, str]:
        """Snapshot the watched fields before anything is typed, or say why
        they can't be watched."""
        if not self.watch_fields:
            return None, ""
        if reopen is None:
            return None, "watch_fields needs a driver that can reopen the record"
        fields = self._read_watched(reopen)
        if fields is None:
            return None, "the watched fields could not be read before the save"
        missing = sorted(set(self.watch_fields) - set(fields))
        if missing:
            return None, (
                f"{len(missing)} watched field(s) could not be read before the save"
            )
        watched = {t: fields[t] for t in self.watch_fields}
        return WriteLens().capture_before(watched, intended_keys=()), ""

    @staticmethod
    def _lens_after(
        fields: Mapping[str, str] | None,
        before: LensSnapshot,
        expected: Mapping[str, str],
    ) -> str:
        """Why the watched fields in ``fields`` (the post-save read of the
        reopened record) show the save touched more than it meant to, or ""
        when every watched field it didn't write is unchanged."""
        if fields is None:
            return "the watched fields could not be read after the save"
        writes = {k: v for k, v in expected.items() if k in before.sibling_keys}
        verdict = WriteLens().verify_after(fields, writes, before)
        if verdict.ok:
            return ""
        return f"watched fields {verdict.code.value}: {verdict.reason}"

    def _lens_hook(
        self,
        reopen: Callable[[Mapping[str, str | None]], Any] | None,
        before: LensSnapshot | None,
        expected: Mapping[str, str],
    ) -> Callable[[Mapping[str, str] | None], str] | None:
        """The watched-fields check the post-save read-back runs on its own
        reopened read, or None when no field is watched."""
        if before is None or reopen is None:
            return None
        return lambda fields: self._lens_after(fields, before, expected)

    # -- outcomes -----------------------------------------------------------
    @staticmethod
    def _confirmed(settled: SettleResult, check: _ScreenCheck) -> bool:
        return (
            settled.outcome is SettleOutcome.COMMITTED
            and settled.lease_committed
            and check.passed
        )

    def _unconfirmed(
        self,
        settled: SettleResult,
        check: _ScreenCheck,
        mode: str,
        item_key: str,
        params: Mapping[str, Any],
        *,
        agent_calls: int = 0,
        program: CompiledProgram | None = None,
    ) -> AutoRunResult:
        return self._result(
            AutoRunOutcome.STOPPED,
            mode,
            item_key=item_key,
            reason=(
                f"save {settled.outcome.value}: {settled.reason}; "
                f"post-save check: {check.reason}"
            ),
            params=params,
            agent_calls=agent_calls,
            submits=settled.submits,
            refuted=check.refuted,
            checked_how=check.checked_how if check.refuted else "unchecked",
            settle=settled,
            program=program,
        )

    def _result(
        self,
        outcome: AutoRunOutcome,
        mode: str,
        *,
        item_key: str,
        reason: str,
        params: Mapping[str, Any],
        agent_calls: int = 0,
        submits: int = 0,
        checked_how: str = "unchecked",
        refuted: bool = False,
        settle: SettleResult | None = None,
        compiled: bool = False,
        program: CompiledProgram | None = None,
        program_path: Path | None = None,
        repaired: tuple[tuple[str, str], ...] = (),
    ) -> AutoRunResult:
        from openadapt.wrap_sdk import WrapOutcome, _build_receipt, _sha256_hex

        if outcome is AutoRunOutcome.VERIFIED:
            wrap_outcome = WrapOutcome.CONFIRMED
        elif submits and refuted:
            wrap_outcome = WrapOutcome.REFUTED
        elif submits:
            wrap_outcome = WrapOutcome.UNCERTAIN
        else:
            wrap_outcome = WrapOutcome.BLOCKED
            checked_how = "unchecked"
        program_sha = program.sha256 if program is not None else None
        receipt = _build_receipt(
            outcome=wrap_outcome,
            checked_how=checked_how,
            action=f"auto_compile:{self.workflow_id}",
            request_key=_sha256_hex({"app": self.app, "item_key": item_key}),
            arguments_sha256=_sha256_hex(dict(params)),
            dispatched=submits > 0,
            identity={
                "workflow_id": self.workflow_id,
                "app": self.app,
                # A digest: the key is built from the record's own values.
                "item_key_sha256": _sha256_hex({"item_key": item_key}),
                "mode": mode,
                "result": outcome.value,
                "agent_calls": agent_calls,
                "submits": submits,
                "program_sha256": program_sha,
            },
            declared_by={
                "workflow_id": "caller",
                "app": "caller",
                "item_key_sha256": "auto_compile",
            },
            reason=reason,
            contract_receipt_sha256=program_sha,
            signing_key=self._receipt_key(),
        )
        return AutoRunResult(
            outcome=outcome,
            mode=mode,
            workflow_id=self.workflow_id,
            app=self.app,
            item_key=item_key,
            agent_calls=agent_calls,
            submits=submits,
            reason=reason,
            receipt=receipt,
            compiled=compiled,
            program_path=program_path,
            program_sha256=program_sha,
            settle=settle,
            repaired=repaired,
        )


def auto_compile(agent: Any, *, workflow_id: str, **options: Any) -> AutoCompiler:
    """``auto_compile(agent, workflow_id="new-contact").run(driver, params)``.

    See ``AutoCompiler`` for the options (``app``, ``cache_dir``, ``key``,
    ``on_before_commit``, ``signing_key``, ``lease``, ``settle_options``,
    ``require_reopen``, ``commit_targets``, ``safe_clicks``, ``constants``,
    ``on_drift_repair``, ``repair_labels``, ``reusable_targets``). ``openadapt.wrap(agent, auto_compile={...})`` builds
    the same thing.
    """
    return AutoCompiler(agent, workflow_id, **options)


# ---------------------------------------------------------------------------
# sign-off before the save
# ---------------------------------------------------------------------------

_VAR_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_NOT_SENT = "(not sent)"


def _card_secrets(card: StagedCard) -> list[str]:
    """Every value the card must not carry: parameters, typed values (also
    those that match no parameter) and values in the recorded steps."""
    raw = [
        *card.params.values(),
        *card.fields.values(),
        *(s.value for s in card.steps if s.value),
    ]
    return sorted({str(v) for v in raw if _fold(str(v))}, key=len, reverse=True)


#: The card fields this computer writes from data; the rest are fixed words,
#: a random id and a timestamp.
_CARD_TEXT_FIELDS = (
    "portal_origin",
    "staged_bindings",
    "control_labels",
    "control_selectors",
    "workflow_summary",
)


def _card_leaks(payload: Mapping[str, Any], secrets: list[str]) -> bool:
    """True when any text field of ``payload`` shows a value from ``secrets``."""
    texts: list[str] = []
    for name in _CARD_TEXT_FIELDS:
        value = payload.get(name)
        if isinstance(value, Mapping):
            texts += [str(k) for k in value] + [str(v) for v in value.values()]
        else:
            texts.append(str(value))
    blob = "\n".join(texts)
    return any(
        _shows(v, blob) or _shows(v, urllib.parse.unquote_plus(blob)) for v in secrets
    )


def zero_phi_prepare_card(
    card: StagedCard, *, card_id: str | None = None
) -> dict[str, Any]:
    """The sign-off card for ``card`` with no typed value in it.

    Each filled field is bound to the parameter it came from (``$name``), or
    to ``(not sent)`` when its value matches no single parameter. A field's
    selector, or any word of it, is never sent: ``control_selectors`` holds
    local identifiers (``control_0``) and ``control_labels`` local names
    (``field 0``), so a record identifier or category in a selector
    (``#row-r98765-outpatient-email``) stays here even when it is none of
    this run's values. Any other text that contains a parameter value or a typed value
    (the app name, the workflow id) is replaced by ``(not sent)``. The origin
    is the scheme, host and port only, never a user name or password in the
    URL. The card id is random, so it says nothing about the record.

    The finished card is checked again: if any text field still shows one of
    those values, ``ValueError`` is raised and nothing should be sent.
    """
    secrets = _card_secrets(card)
    folded = [_fold(v) for v in secrets]

    def scrub(text: str) -> str:
        low = _fold(text)
        return _NOT_SENT if any(v in low for v in folded) else text

    bindings: dict[str, str] = {}
    labels: dict[str, str] = {}
    selectors: dict[str, str] = {}
    for index, (target, value) in enumerate(card.fields.items()):
        sources = [k for k, v in card.params.items() if str(v) == value]
        if len(sources) == 1 and _fold(value) and _VAR_NAME.match(sources[0]):
            bindings[str(index)] = f"${sources[0]}"
        else:
            bindings[str(index)] = _NOT_SENT
        # Local identifiers only: a word of the page's selector can be a
        # record's data, and the binding already names the parameter.
        labels[str(index)] = f"field {index}"
        selectors[str(index)] = f"control_{index}"
    origin = ""
    for step in card.steps:
        if step.op == "goto":
            url = urllib.parse.urlsplit(step.target)
            host = url.hostname or ""
            if url.scheme and host:
                port = f":{url.port}" if url.port else ""
                origin = f"{url.scheme}://{host}{port}"
            break
    origin = scrub(origin or f"app:{card.app}")
    summary = scrub(
        f"{card.workflow_id}: {len(card.fields)} field(s) staged, "
        "saved by the save control"
    )
    payload = {
        "card_id": card_id or f"ac_{uuid.uuid4().hex}",
        "portal_origin": origin if origin != _NOT_SENT else "app",
        "staged_bindings": bindings,
        "unresolved_slots": [],
        "control_labels": labels,
        "control_selectors": selectors,
        "created_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "workflow_summary": summary,
        "commit_mode": "DRAFT_TO_COMMIT",
        "redacted_preview": True,
    }
    if _card_leaks(payload, secrets):
        raise ValueError("the sign-off card still shows a typed value; not sent")
    return payload


class _CloudPrepareGate:
    """The callable ``cloud_prepare_gate`` returns."""

    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        *,
        timeout_s: float,
        poll_s: float,
        request_timeout_s: float,
        sleep: Callable[[float], None],
        clock: Callable[[], float],
    ) -> None:
        self.url = base_url.rstrip("/") + "/api/prepare"
        self.api_key = api_key or None
        self.timeout_s = timeout_s
        self.poll_s = poll_s
        self.request_timeout_s = request_timeout_s
        self.sleep = sleep
        self.clock = clock
        self.last_card_id: str | None = None
        self.last_status: str = "not sent"
        self._opener = no_redirect_opener()

    def _call(
        self, url: str, body: Mapping[str, Any] | None = None, *, timeout_s: float
    ) -> Any:
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            url, data=data, headers=headers, method="POST" if data else "GET"
        )
        # Redirects are refused, so the API key goes only to base_url.
        with self._opener.open(req, timeout=timeout_s) as resp:
            return json.loads(resp.read() or b"null")

    def __call__(self, card: StagedCard) -> bool:
        try:
            payload = zero_phi_prepare_card(card)
        except ValueError as exc:
            self.last_status = f"not queued: {exc}"
            return False
        card_id = payload["card_id"]
        self.last_card_id = card_id
        deadline = self.clock() + max(0.0, self.timeout_s)
        # The enqueue counts against the same budget as the polls, and no
        # request waits longer than what is left of it.
        left = deadline - self.clock()
        if left <= 0:
            self.last_status = "not queued: timed out before the enqueue"
            return False
        try:
            sent = self._call(
                self.url,
                {"type": "enqueue", "card": payload},
                timeout_s=min(self.request_timeout_s, left),
            )
        except (urllib.error.URLError, OSError, ValueError, HTTPException) as exc:
            self.last_status = f"not queued: {exc}"
            return False
        if not isinstance(sent, Mapping) or sent.get("accepted") is not True:
            self.last_status = f"not queued: {sent!r}"
            return False
        query = self.url + "?" + urllib.parse.urlencode({"card_id": card_id})
        while True:
            left = deadline - self.clock()
            if left <= 0:
                self.last_status = "timed out while pending"
                return False
            try:
                # Never longer than what is left of the budget (left > 0).
                answer = self._call(query, timeout_s=min(self.request_timeout_s, left))
            except (urllib.error.URLError, OSError, ValueError, HTTPException) as exc:
                self.last_status = f"status unreadable: {exc}"
                return False
            status = answer.get("status") if isinstance(answer, Mapping) else None
            if not isinstance(answer, Mapping) or answer.get("card_id") != card_id:
                self.last_status = f"status for another card: {answer!r}"
                return False
            # An approval that arrives after the deadline is not accepted.
            if self.clock() >= deadline:
                self.last_status = "timed out while pending"
                return False
            self.last_status = str(status)
            if status == "approved":
                return True
            if status != "pending":
                return False
            self.sleep(max(0.0, min(self.poll_s, deadline - self.clock())))


def cloud_prepare_gate(
    base_url: str,
    api_key: str | None = None,
    *,
    timeout_s: float = 600.0,
    poll_s: float = 2.0,
    request_timeout_s: float = 10.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[StagedCard], bool]:
    """An ``on_before_commit`` that waits for a person to sign off the save.

    It posts ``{"type": "enqueue", "card": zero_phi_prepare_card(card)}`` to
    ``<base_url>/api/prepare`` (``Authorization: Bearer <api_key>``), then
    polls ``GET <base_url>/api/prepare?card_id=<id>`` every ``poll_s``. It
    returns True only when the status is ``approved``. ``rejected``,
    ``not_found``, an answer for a different card, any HTTP or network error,
    and ``timeout_s`` passing while ``pending`` all return False, and then
    ``auto_compile`` sends nothing.

    The returned callable keeps ``last_card_id`` and ``last_status`` for logs.
    """
    return _CloudPrepareGate(
        base_url,
        api_key,
        timeout_s=timeout_s,
        poll_s=poll_s,
        request_timeout_s=request_timeout_s,
        sleep=sleep,
        clock=clock,
    )
