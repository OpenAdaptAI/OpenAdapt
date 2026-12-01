"""Playwright-driven reference backend (sync API, chromium, headless-capable).

Implements the `openadapt_flow.backend.Backend` protocol against a Playwright
`Page`: full-viewport PNG screenshots, mouse clicks at pixel coordinates,
keyboard typing, and key/chord presses. Viewport is fixed at 1280x800 with
deviceScaleFactor=1 so CSS pixels equal screenshot pixels.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import math
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Iterator, Literal, Optional, Sequence
from urllib.parse import urlsplit

from openadapt_flow.backends._field_metadata_js import (
    _CREDENTIAL_AT_JS,
    _CREDENTIAL_KINDS,
    _DISPLAYED_TEXT_AT_JS,
    _EDITABLE_VALUE_JS,
    _FIELD_CREDENTIAL_JS,
    _FIELD_LABEL_JS,
    _TEXT_VALUE_AT_JS,
)
from openadapt_flow.backends._frame_js import (  # noqa: F401 - re-exported
    _FRAME_BOUNDARY_JS,
    _FRAME_SELECTOR_JS,
    _HAS_SHADOW_JS,
    _HIT_TAG_JS,
    _PROJECT_FRAME_POINT_JS,
)
from openadapt_flow.backends._page_quiescence import PageQuiescence
from openadapt_flow.backends._server_responses import ServerResponseLog
from openadapt_flow.runtime.step_timing import timed_span

if TYPE_CHECKING:  # pragma: no cover
    from playwright.sync_api import Page

from openadapt_flow.backend import (
    ActionDeliveryUncertain,
    StructuralElementNotActionable,
    StructuralResolutionRefused,
)
from openadapt_flow.ir import (
    ActionDeliveryReceipt,
    FormIdentity,
    NativeSelectContract,
    StructuralHandle,
    StructuralLocator,
    SubmitBinding,
)
from openadapt_flow.runtime.resolver import (
    structural_resolution_fingerprint,
    visual_resolution_point_fingerprint,
)
from openadapt_flow.submit_binding import (
    OBSERVE_SUBMIT_BINDING_JS,
    SUBMIT_BINDING_FIELD_SELECTOR,
    form_values_from_page,
    form_values_record,
    observation_from_page,
    verify_form_identity,
    verify_submit_binding,
)
from openadapt_flow.wire_check import (
    ExpectedSubmission,
    WireCheck,
    expected_submission,
)

VIEWPORT: tuple[int, int] = (1280, 800)
# Secret-masked screenshots must not keep bytes from a changing frame tree.
# Login pages often attach and detach iframes for a few seconds after a click.
# Retry until the tree is quiet. Still refuse if it never settles.
_MASKED_SCREENSHOT_TIMEOUT_S = 8.0
_DIALOG_CAPTURE_WAIT_S = 120.0
_MASKED_SCREENSHOT_RETRY_SLEEP_S = 0.05
# A capture that overlaps a navigation commit (a form POST answered with a
# redirect, for example) fails in Chromium with "Unable to capture
# screenshot" or stalls until Playwright's timeout. Such a failure says
# nothing about the page; wait for the new document and capture again.
_NAVIGATION_SCREENSHOT_TIMEOUT_S = 30.0
_NAVIGATION_SCREENSHOT_ATTEMPT_TIMEOUT_MS = 10_000
# Captures interrupted by a navigation (a form inside an iframe saving and
# loading the next page) or by a browser dialog, which is answered by the step
# that expects it or dismissed as unexpected. Retried, never accepted.
_NAVIGATION_CAPTURE_ERRORS = (
    "Frame is currently attempting a navigation",
    "Navigation interrupted",
    # "interrupted evaluation" and, while a person answers it, "prevents
    # evaluation".
    "JavaScript dialog",
)
_TRANSIENT_SCREENSHOT_ERRORS = (
    "Unable to capture screenshot",
    "Timeout",
    "Execution context was destroyed",
    *_NAVIGATION_CAPTURE_ERRORS,
)

# How long a click that reported its page closed waits for the page to read
# as closed before the close counts as confirmed.
_PAGE_CLOSE_CONFIRM_S = 1.0


def _is_target_closed_error(exc: BaseException) -> bool:
    """Whether Playwright reported the page, context or browser closed."""
    return type(exc).__name__ == "TargetClosedError"


_MODIFIER_ALIASES = {
    "meta": "Meta",
    "cmd": "Meta",
    "command": "Meta",
    "ctrl": "Control",
    "control": "Control",
    "alt": "Alt",
    "option": "Alt",
    "shift": "Shift",
}

_NAMED_KEYS = {
    "enter": "Enter",
    "return": "Enter",
    "tab": "Tab",
    "escape": "Escape",
    "esc": "Escape",
    "backspace": "Backspace",
    "delete": "Delete",
    "space": "Space",
    "home": "Home",
    "end": "End",
    "pageup": "PageUp",
    "pagedown": "PageDown",
    "arrowup": "ArrowUp",
    "arrowdown": "ArrowDown",
    "arrowleft": "ArrowLeft",
    "arrowright": "ArrowRight",
}

_TOKEN_ATTRIBUTE_PREFIX = "data-openadapt-actuation-"

# Explicit application-owned DOM contracts for live context identity. These
# markers belong in ``<head>`` so the backend never derives a workflow or
# session identity from arbitrary body text that may contain customer data:
#
#   <meta name="openadapt-session-identity" content="<64 lowercase hex>">
#   <meta name="openadapt-workflow-state" content="eligibility.review">
#   <meta name="openadapt-application-version" content="8.0.0.3">
#
# The session marker is an opaque digest. The workflow marker is a bounded,
# lowercase machine token that the application author promises is PHI-free
# (state names such as ``eligibility.review``, never record values).
_SESSION_IDENTITY_META = "openadapt-session-identity"
_ENVIRONMENT_IDENTITY_META = "openadapt-environment-identity"
_WORKFLOW_STATE_IDENTITY_META = "openadapt-workflow-state"
_APPLICATION_VERSION_META = "openadapt-application-version"
_SESSION_IDENTITY_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_APPLICATION_VERSION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+/-]{0,127}$")
_WORKFLOW_STATE_IDENTITY_PATTERN = re.compile(
    r"^[a-z0-9](?:[a-z0-9._:-]{0,126}[a-z0-9])?$"
)


class ScreenshotMaskStabilityError(RuntimeError):
    """The browser frame tree changed across every masked screenshot attempt."""


@dataclass
class _StructuralGuard:
    """Private one-shot binding retaining only token, scope, and frame selectors."""

    token: str
    scope: Any
    frame_path: tuple[str, ...]
    context: dict[str, str] = field(default_factory=dict)


@dataclass
class _NativeSelectBinding:
    """Exact control retained across capture or delivery/readback."""

    guard: _StructuralGuard
    selector: str
    options: list[dict[str, Any]]
    value: Optional[str] = None
    label: Optional[str] = None


@dataclass
class _CoordinateGuard:
    """One-shot visual target lease in one exact document/frame context."""

    point: tuple[int, int]
    local_point: tuple[float, float]
    fingerprint: str
    token: str
    offset: tuple[float, float]
    allow_editable: bool
    scope: Any
    frame_path: tuple[str, ...]
    context: dict[str, str] = field(default_factory=dict)


@dataclass
class _KeyboardGuard:
    """One-shot focused-element lease in one exact document/frame context."""

    point: tuple[int, int]
    local_point: tuple[float, float]
    fingerprint: str
    token: str
    scope: Any
    frame_path: tuple[str, ...]
    context: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _FramePoint:
    """A top-level point projected into one concrete document viewport."""

    scope: Any
    x: float
    y: float
    frame_path: tuple[str, ...]


# The descriptor stays inside the page-local guard store. It binds the exact
# actionable node, its ancestry, and the enclosing record row while excluding
# the target's own cell (the same identity boundary as ``structured_text_at``).
# Repeated sibling structures count as record rows too (#1559): many apps build
# a worklist from div rows, CSS-grid rows or cards, with no tr, li or role.
# Two siblings are peers when they share a tag, at least one class (state
# classes such as active or selected ignored; two class-less siblings match)
# and the same shape, counting only children that carry text or a control (an
# empty unread dot or an icon does not change the shape). A control is never
# its own row, and peers that each hold a data-entry field are form field
# groups, not rows. Peers are loose on purpose: over-counting look-alike rows
# fails closed, under-counting signs the wrong chart.
_REPEATED_ROW_HELPERS_JS = r"""
    const cleanText = (value) => (value || '').replace(/\s+/g, ' ').trim();
    const STATE_CLASS = /^(?:active|selected|hover|hovered|focus|focused|disabled|open|opened|expanded|collapsed|checked|current|highlighted|even|odd|first|last|visible|hidden|show|shown|(?:is|has)-.+)$/i;
    const classesOf = (el) => Array.from(el.classList).filter((name) => !STATE_CLASS.test(name));
    const FIELD = 'input:not([type="button"]):not([type="submit"]):not([type="reset"])' +
        ':not([type="checkbox"]):not([type="radio"]):not([type="hidden"]):not([type="image"]),' +
        ' select, textarea, [contenteditable=""], [contenteditable="true"], [role="textbox"]';
    const CONTROL = 'button, a[href], input, select, textarea, [role="button"],' +
        ' [role="link"], [role="menuitem"], [role="tab"], [role="checkbox"], [role="radio"]';
    const meaningful = (child) => (child.textContent || '').trim() !== '' ||
        child.matches(CONTROL) || child.querySelector(CONTROL) !== null;
    const shapeOf = (el) => Array.from(el.children).filter(meaningful)
        .map((child) => child.tagName).join(',');
    const alike = (a, b) => {
        if (a.tagName !== b.tagName) return false;
        const ca = classesOf(a);
        const cb = classesOf(b);
        const classes = (ca.length === 0 && cb.length === 0) ||
            ca.some((name) => cb.includes(name));
        return classes && shapeOf(a) === shapeOf(b);
    };
    const repeatedPeers = (el) => {
        const parent = el.parentElement;
        if (!parent || parent === document.documentElement) return [];
        return Array.from(parent.children).filter((child) => alike(child, el));
    };
    // What a person reads as the control's name: aria-label, title, text,
    // value, alt.
    const accessibleName = (el) => cleanText(
        el.getAttribute('aria-label') || el.getAttribute('title') ||
        el.textContent || el.getAttribute('value') || el.getAttribute('alt') || ''
    );
    const siblingsLike = (el, controlTag) => {
        const parent = el.parentElement;
        const classes = classesOf(el);
        if (!parent || parent === document.documentElement || !classes.length) return [];
        return Array.from(parent.children).filter((child) =>
            child.tagName === el.tagName &&
            classesOf(child).some((name) => classes.includes(name)) &&
            child.getElementsByTagName(controlTag).length > 0);
    };
    const repeatedRows = (node) => {
        const found = [];
        if (node.matches(FIELD)) return found;
        const clicked = node.closest(CONTROL);
        let cursor = node;
        for (let depth = 0; cursor && depth < 10; depth += 1) {
            if (cursor === document.body || cursor === document.documentElement) break;
            if (!(cursor === node && cursor.matches(CONTROL))) {
                let peers = repeatedPeers(cursor);
                if (peers.length < 2 && clicked && cursor !== clicked && cursor.contains(clicked)) {
                    // Rows whose badges differ have no same-shape peers.
                    // Same-tag siblings that share a class and each hold a
                    // control like the clicked one are rows too.
                    peers = siblingsLike(cursor, clicked.tagName);
                }
                if (peers.length >= 2 && !peers.every((peer) => peer.querySelector(FIELD))) {
                    found.push(cursor);
                }
            }
            cursor = cursor.parentElement;
        }
        return found;
    };
    // One evaluation reads each element's text once.
    const textMemo = new Map();
    const textOf = (el) => {
        let text = textMemo.get(el);
        if (text === undefined) {
            text = cleanText(el.textContent);
            textMemo.set(el, text);
        }
        return text;
    };
    // A row's header: the direct child of the row that holds its heading (an
    // h1-h6, role=heading or legend), or a first child made of several parts
    // whose first plain text is the heading. [header child, heading text] or
    // null.
    const headerOf = (row) => {
        const heading = row.querySelector('h1, h2, h3, h4, h5, h6, [role="heading"], legend');
        if (heading) {
            let child = heading;
            while (child.parentElement && child.parentElement !== row) child = child.parentElement;
            if (child.parentElement === row) return [child, textOf(heading)];
        }
        const first = row.firstElementChild;
        if (first && first.children.length > 1) {
            const label = Array.from(first.children).find((part) =>
                textOf(part) && !part.matches(CONTROL) && !part.querySelector(CONTROL));
            if (label) return [first, textOf(label)];
        }
        return null;
    };
    // An element's text without any descendant of the given tag (the clicked
    // control's): a row's identity apart from its action buttons, whatever
    // they are labelled.
    const textWithout = (el, tag) => {
        if (!tag) return textOf(el);
        const clone = el.cloneNode(true);
        for (const part of Array.from(clone.getElementsByTagName(tag))) part.remove();
        if (clone.tagName === tag.toUpperCase()) return '';
        return cleanText(clone.textContent);
    };
"""

_DESCRIBE_TARGET_JS = (
    r"""(node) => {
    const clean = (value) => (value || '').replace(/\s+/g, ' ').trim();
"""
    + _REPEATED_ROW_HELPERS_JS
    + r"""
    const own = node.closest(
        'td, th, [role="cell"], [role="gridcell"]'
    ) || node.closest(CONTROL) || node;
    const identityOf = (row) => {
        // A row/list item with an explicit accessible name has already
        // declared its record identity. Prefer that stable application-owned
        // signal over concatenating every sibling control label, which would
        // make harmless button renames look like a record-identity change.
        const declaredIdentity = clean(
            row.getAttribute('data-openadapt-identity') ||
            row.getAttribute('aria-label') ||
            ''
        );
        const path = [];
        let cursor = own;
        while (cursor && cursor !== row) {
            const parent = cursor.parentElement;
            if (!parent) break;
            path.unshift(Array.prototype.indexOf.call(parent.children, cursor));
            cursor = parent;
        }
        const clone = row.cloneNode(true);
        if (cursor === row && own !== row) {
            let cloneOwn = clone;
            for (const index of path) {
                cloneOwn = cloneOwn && cloneOwn.children[index];
            }
            if (cloneOwn) cloneOwn.remove();
        }
        return declaredIdentity || clean(clone.textContent || '');
    };
    let row = node.closest('tr, [role="row"], li, [role="listitem"]');
    let rowIdentity = row ? identityOf(row) : '';
    let repeated = false;
    let rowUncountable = false;
    // The outermost element the identity was read from (the row itself, or
    // the outer level a nested row's identity was combined with).
    let scope = row;
    // How the identity was read: 'row' (the row's text) or 'header' (a
    // section header's text); the census compares candidates the same way.
    let mode = 'row';
    if (!row) {
        // No table or list markup: the nearest repeated sibling structure is
        // the row. Its identity is its heading when every peer's heading is
        // unique (section cards: "Medications", whatever the patient), else
        // its text minus the clicked cell. When that identity repeats across
        // the document (a "Visit note" line in every patient card), the next
        // repeated level up is added until it doesn't or no level is left.
        const levels = repeatedRows(node).filter((level) => level.contains(own) || level === own);
        // Heading-only identity applies only when the clicked control sits in
        // the header with the heading (a section's Edit next to its title),
        // and the headings that peers carry are unique. Then the identity is
        // the header's text without its controls ("Medications"), whatever
        // the record in the body. Anywhere else the row's full text is the
        // identity.
        const clickedControl = node.closest(CONTROL);
        const levelIdentity = (level) => {
            const header = headerOf(level);
            if (header && header[1] && clickedControl && header[0] !== level &&
                    header[0].contains(clickedControl)) {
                const heads = repeatedPeers(level).map((peer) => headerOf(peer))
                    .filter((found) => found && found[1]).map((found) => found[1]);
                if (new Set(heads).size === heads.length) {
                    return [textWithout(header[0], clickedControl.tagName), 'header'];
                }
            }
            return [identityOf(level), 'row'];
        };
        const repeatsInDocument = (level) => {
            const text = textOf(level);
            let count = 0;
            for (const other of document.getElementsByTagName(level.tagName)) {
                if (textOf(other) === text && alike(other, level)) count += 1;
                if (count > 1) return true;
            }
            return false;
        };
        for (let index = 0; index < levels.length; index += 1) {
            const [text, textMode] = levelIdentity(levels[index]);
            if (!text) continue;
            row = levels[index];
            rowIdentity = text;
            mode = textMode;
            repeated = true;
            // The outer level's own text: everything outside the inner rows
            // it holds (a card's patient heading). A plain group of rows has
            // none, and combining with it would only add its other rows.
            const ownTextOf = (outer, inner) => {
                const clone = outer.cloneNode(true);
                const innerClasses = classesOf(inner);
                for (const part of Array.from(clone.getElementsByTagName(inner.tagName))) {
                    const classes = classesOf(part);
                    const same = innerClasses.length === 0
                        ? classes.length === 0
                        : classes.some((name) => innerClasses.includes(name));
                    if (same) part.remove();
                }
                return cleanText(clone.textContent);
            };
            let level = index;
            while (repeatsInDocument(levels[level]) && level + 1 < levels.length) {
                const outerText = ownTextOf(levels[level + 1], levels[level]);
                if (!outerText) break;
                level += 1;
                rowIdentity = rowIdentity + ' | ' + outerText;
                mode = 'row';
            }
            scope = levels[level];
            break;
        }
        // A repeated structure with no readable identity is a row nothing
        // can count only when the clicked control's accessible name repeats
        // too (every row's button reads "Open"). A menu or toolbar of
        // uniquely named items is not a worklist.
        if (!row && levels.length > 0) {
            const control = node.closest(CONTROL) || node;
            const name = accessibleName(control);
            if (name) {
                let same = 0;
                for (const other of document.getElementsByTagName(control.tagName)) {
                    if (accessibleName(other) === name) same += 1;
                }
                rowUncountable = same >= 2;
            }
        }
    }
    const ancestry = [];
    let cursor = node;
    for (let depth = 0; cursor && depth < 8; depth += 1) {
        const parent = cursor.parentElement;
        ancestry.push([
            cursor.tagName.toLowerCase(),
            cursor.id || '',
            cursor.getAttribute('role') || '',
            parent
                ? Array.prototype.indexOf.call(parent.children, cursor)
                : -1,
        ]);
        if (cursor === row) break;
        cursor = parent;
    }
    // Retain the complete live DOM state for the bounded record boundary,
    // excluding only OpenAdapt's own random lease attribute.  This remains in
    // the page-local guard store; it is never returned in a report.  Comparing
    // the final state, rather than treating every MutationObserver callback as
    // irreversible, admits framework-owned hover/actionability churn only
    // when the exact same Element and DOM state have been restored.
    const boundary = (row || node).cloneNode(true);
    for (const candidate of [boundary, ...boundary.querySelectorAll('*')]) {
        for (const attr of Array.from(candidate.attributes || [])) {
            if (attr.name.startsWith('data-openadapt-actuation-')) {
                candidate.removeAttribute(attr.name);
            }
        }
    }
    return {
        descriptor: JSON.stringify([
            1,
            [
                node.tagName.toLowerCase(),
                node.id || '',
                node.getAttribute('role') || '',
                node.getAttribute('aria-label') || '',
                node.getAttribute('name') || '',
                node.getAttribute('type') || '',
                clean(node.textContent).slice(0, 256),
            ],
            ancestry,
            rowIdentity,
            boundary.outerHTML,
        ]),
        rowIdentity: rowIdentity,
        row: row,
        repeated: repeated,
        rowUncountable: rowUncountable,
        scope: scope,
        mode: mode,
    };
}"""
)

_INSTALL_GUARD_BODY_JS = (
    r"""
    const observeSubmitBinding = """
    + OBSERVE_SUBMIT_BINDING_JS
    + r""";
    const observed = describe(el);
    let recordTie = observed.rowIdentity;
    if (args.requireRowIdentity && !recordTie && args.submitBinding) {
        // No row identity: an unlabeled control may still be tied to the
        // record the program entered, by its recorded submit binding. Python
        // verified this exact observation against the compiled binding; the
        // guard proves the element still yields it, atomically with install.
        const fills = window[args.submitBinding.fillKey];
        const live = observeSubmitBinding(el, Array.isArray(fills) ? fills : []);
        if (live.canon === args.submitBinding.expected) {
            recordTie = 'submit-binding';
        }
    }
    if (args.requireRowIdentity && !recordTie && args.admitFormField) {
        // Opt-in (backend ``keyboard_admits_form_fields``): a focused,
        // uniquely identified data-entry control on a form that has no record
        // row yet (a new-record form). The lease binds this exact element;
        // its identity is still verified against the compiled structured
        // template by the readback that follows, so this only replaces the
        // missing row tie, never the identity check.
        const type = (el.getAttribute('type') || '').toLowerCase();
        if (el.matches('input, select, textarea') && el.id &&
                !['hidden', 'password', 'submit', 'button', 'reset', 'image',
                  'file'].includes(type) &&
                document.querySelectorAll('#' + CSS.escape(el.id)).length === 1) {
            recordTie = 'form-field:' + el.id;
        }
    }
    if (args.requireRowIdentity && !recordTie) return null;
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    if (!el.isConnected || rect.width <= 0 || rect.height <= 0 ||
            style.visibility === 'hidden' || style.display === 'none' ||
            Number(style.opacity || '1') === 0) {
        return null;
    }
    const cx = Math.round(rect.x + rect.width / 2);
    const cy = Math.round(rect.y + rect.height / 2);
    const ax = Number.isFinite(args.x) ? Number(args.x) : cx;
    const ay = Number.isFinite(args.y) ? Number(args.y) : cy;
    if (ax < 0 || ay < 0 || ax >= window.innerWidth ||
            ay >= window.innerHeight) {
        return null;
    }
    const top = document.elementFromPoint(ax, ay);
    if (!top || !(top === el || el.contains(top))) return null;
    let tokenMap = window[args.storeKey];
    if (!(tokenMap instanceof Map)) {
        tokenMap = new Map();
        Object.defineProperty(window, args.storeKey, {
            value: tokenMap,
            configurable: true,
        });
    }
    el.setAttribute(args.tokenAttribute, args.token);
    const entry = {
        el: el,
        descriptor: observed.descriptor,
        submitBinding: args.submitBinding || null,
        observer: null,
        contextObserver: null,
        context: {},
        invalidate: null,
        focusListener: null,
        nativeFocus: null,
        nativeFocusChanged: false,
        stopNativeFocusTracking: null,
    };
    // A native selection may acquire focus later, but only from the exact
    // unchanged focus chain observed during structural resolution.
    if (el.localName === 'select') {
        const focusChain = [];
        try {
            let win = window;
            for (let depth = 0; depth < 9; depth++) {
                focusChain.push({win, active: win.document.activeElement});
                if (win === win.top) break;
                win = win.parent;
            }
            if (focusChain[focusChain.length - 1].win === win.top) {
                entry.nativeFocus = focusChain;
            }
        } catch (_) { entry.nativeFocus = null; }
        if (entry.nativeFocus) {
            const changed = () => { entry.nativeFocusChanged = true; };
            for (const item of entry.nativeFocus) {
                item.win.document.addEventListener('focusin', changed, true);
                item.win.document.addEventListener('focusout', changed, true);
            }
            entry.stopNativeFocusTracking = () => {
                for (const item of entry.nativeFocus) {
                    item.win.document.removeEventListener('focusin', changed, true);
                    item.win.document.removeEventListener('focusout', changed, true);
                }
            };
        }
    }
    const invalidate = () => {
        if (entry.stopNativeFocusTracking) entry.stopNativeFocusTracking();
        if (entry.observer) entry.observer.disconnect();
        if (entry.contextObserver) entry.contextObserver.disconnect();
        if (entry.focusListener) {
            el.removeEventListener('blur', entry.focusListener, true);
        }
        for (const candidate of document.querySelectorAll(
                '[' + args.tokenAttribute + ']')) {
            if (candidate.getAttribute(args.tokenAttribute) === args.token) {
                candidate.removeAttribute(args.tokenAttribute);
            }
        }
        tokenMap.delete(args.token);
    };
    entry.invalidate = invalidate;
    if (args.requireFocused) {
        if (document.activeElement !== el) {
            invalidate();
            return null;
        }
        entry.focusListener = invalidate;
        el.addEventListener('blur', entry.focusListener, true);
    }
    tokenMap.set(args.token, entry);
    return {
        point: [ax, ay],
        offset: [ax - rect.x, ay - rect.y],
        region: [
            Math.round(rect.x),
            Math.round(rect.y),
            Math.round(rect.width),
            Math.round(rect.height),
        ],
        identity: observed.rowIdentity,
    };
"""
)

# True when the element is fully transparent. Such a control is laid over its
# own visible box on purpose, so the bind guard refusing it is not occlusion.
_TRANSPARENT_JS = "el => Number(window.getComputedStyle(el).opacity || '1') === 0"

#: Records, from the first moment the window sees it, which element each
#: trusted pointer event of a click reached. Read back right after the click
#: (:meth:`PlaywrightBackend.act_structural`): input that reached anything but
#: the verified element (a toast or modal that appeared between the check and
#: the click) is reported, never retried.
_ARM_DISPATCH_WITNESS_JS = """(el, key) => {
  const w = el.ownerDocument.defaultView;
  const seen = [];
  const types = ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'];
  const f = e => {
    if (!e.isTrusted) return;
    const path = typeof e.composedPath === 'function' ? e.composedPath() : [];
    seen.push({type: e.type, hit: path.includes(el) || el.contains(e.target)});
  };
  for (const t of types) w.addEventListener(t, f, true);
  Object.defineProperty(w, key, {configurable: true, value: () => {
    for (const t of types) w.removeEventListener(t, f, true);
    delete w[key];
    return seen;
  }});
}"""

#: The whole interruption a dismiss control belongs to: its container's full
#: text, accessible title and the page's title, so a class is matched on the
#: whole dialog, never on its button word (openadapt_flow.interruptions).
_INTERRUPTION_TEXT_JS = """(el, texts) => {
  const DIALOG = '[role=dialog],[role=alertdialog],[role=alert],[role=status],' +
                 '[aria-modal=true],dialog';
  const visible = n => {
    const r = n.getBoundingClientRect();
    const cs = n.ownerDocument.defaultView.getComputedStyle(n);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' &&
           cs.display !== 'none';
  };
  const floating = n => {
    for (let a = n; a && a.nodeType === 1; a = a.parentElement) {
      if (a.matches(DIALOG)) return a;
      const pos = a.ownerDocument.defaultView.getComputedStyle(a).position;
      if (pos === 'fixed' || pos === 'sticky') return a;
    }
    return null;
  };
  let box = null;
  if (el) {
    box = floating(el);
  } else {
    const all = [...document.querySelectorAll(DIALOG)].filter(visible)
      .filter(n => texts.every(t => (n.innerText || '').includes(t)));
    const outer = all.filter(n => !all.some(m => m !== n && m.contains(n)));
    if (outer.length === 1) box = outer[0];
  }
  if (!box) return null;
  let title = box.getAttribute('aria-label') || '';
  const by = box.getAttribute('aria-labelledby');
  if (!title && by) {
    title = by.split(/\\s+/).map(i => {
      const t = box.ownerDocument.getElementById(i);
      return t ? t.innerText : '';
    }).join(' ');
  }
  return {text: box.innerText || '', title: title.trim(),
          window: box.ownerDocument.title || ''};
}"""

_BIND_STRUCTURAL_TARGET_JS = (
    "(el, args) => { const describe = "
    + _DESCRIBE_TARGET_JS
    + ";"
    + _INSTALL_GUARD_BODY_JS
    + "}"
)

# The element a guarded coordinate click binds: the nearest actionable
# control containing the resolved point. The submit-binding probe binds the
# same element, so the observation it verifies is the one the lease guards.
GUARDED_ACTIONABLE_SELECTOR = (
    'button, a[href], input[type="button"], input[type="submit"],'
    ' input[type="reset"], input[type="checkbox"], input[type="radio"],'
    " select,"
    ' [role="button"], [role="link"], [role="menuitem"],'
    ' [role="tab"], [role="option"], [role="checkbox"],'
    ' [role="radio"], [role="switch"]'
)

#: The focused element's own facts, in its document (``focus_identity``).
_FOCUS_IDENTITY_JS = r"""(el) => {
    const doc = el.ownerDocument;
    if (el === doc.body || el === doc.documentElement) return {none: true};
    // activeElement names a shadow host when the focus is inside its shadow
    // root. An open root is not followed, and a registered custom element may
    // hide a closed one: either way the focused control can't be told apart.
    // An unregistered element with a dash (an Angular or other framework
    // component without a shadow root) is an ordinary element.
    if (el.shadowRoot) return {unreadable: true};
    if (el.localName.includes('-') && window.customElements
        && doc.defaultView.customElements.get(el.localName)) return {unreadable: true};
    const count = (sel) => {
        try { return doc.querySelectorAll(sel).length; } catch (e) { return 0; }
    };
    const testid = el.getAttribute('data-testid') || null;
    const id = el.id || null;
    // An option is active only inside the listbox the control names by
    // aria-controls: aria-activedescendant points at one of its role=option
    // elements, or one of them is aria-selected.
    let active = false;
    const boxId = el.getAttribute('aria-controls');
    const box = boxId ? doc.getElementById(boxId) : null;
    if (box && box.getAttribute('role') === 'listbox') {
        const activeId = el.getAttribute('aria-activedescendant');
        const option = activeId ? doc.getElementById(activeId) : null;
        if (option) {
            active = option.getAttribute('role') === 'option' && box.contains(option);
        } else {
            active = !!box.querySelector('[role="option"][aria-selected="true"]');
        }
    }
    let top = false;
    try { top = doc.defaultView === doc.defaultView.top; } catch (e) { top = false; }
    return {
        none: false,
        tag: el.localName,
        testid: testid,
        testid_count: testid ? count('[data-testid="' + CSS.escape(testid) + '"]') : 0,
        id: id,
        id_count: id ? count('#' + CSS.escape(id)) : 0,
        active_option: active,
        top: top,
    };
}"""
#: The first line of an ARIA snapshot: ``- role "name"``.
_ARIA_LINE = re.compile(r'^\s*-\s+([a-z]+)(?:\s+"((?:[^"\\]|\\.)*)")?')

_BIND_COORDINATE_TARGET_JS = (
    r"""(args) => {
    const hit = document.elementFromPoint(args.x, args.y);
    if (!hit) return null;
    const actionable = """
    + json.dumps(GUARDED_ACTIONABLE_SELECTOR)
    + r""";
    const editable =
        ', input:not([type]), input[type="text"], input[type="search"],' +
        ' input[type="email"], input[type="url"], input[type="tel"],' +
        ' input[type="password"], input[type="number"], input[type="date"],' +
        ' input[type="time"], input[type="datetime-local"],' +
        ' input[type="month"], input[type="week"], textarea,' +
        ' [contenteditable=""], [contenteditable="true"], [role="textbox"]';
    const el = hit.closest(
        actionable + (args.allowEditable ? editable : '')
    );
    // Canvas/maps, sliders/ranges, text-editing caret positions, and generic
    // onclick regions are coordinate-semantic. They cannot be upgraded into
    // an element-level identity-bound click and must remain refused.
    if (!el || el.matches('canvas, input[type="range"], [role="slider"]')) {
        return null;
    }
    const describe = """
    + _DESCRIBE_TARGET_JS
    + ";"
    + _INSTALL_GUARD_BODY_JS
    + "}"
)

_BIND_FOCUSED_TARGET_JS = (
    r"""(args) => {
    const el = document.activeElement;
    if (!el || el === document.body || el === document.documentElement) {
        return null;
    }
    const describe = """
    + _DESCRIBE_TARGET_JS
    + ";"
    + _INSTALL_GUARD_BODY_JS
    + "}"
)

# Observe the submit binding of the control at a point: the same element a
# guarded coordinate click would bind, against the fields typed into so far.
_SUBMIT_BINDING_AT_JS = (
    r"""(args) => {
    const hit = document.elementFromPoint(args.x, args.y);
    if (!hit) return null;
    const control = hit.closest("""
    + json.dumps(GUARDED_ACTIONABLE_SELECTOR)
    + r""");
    if (!control || control.matches(
            'canvas, input[type="range"], [role="slider"]')) {
        return null;
    }
    const observe = """
    + OBSERVE_SUBMIT_BINDING_JS
    + r""";
    const fills = window[args.fillKey];
    return observe(
        control, Array.isArray(fills) ? fills : [], window[args.fillKey + '_hidden']
    );
}"""
)

# Remember the field that is about to receive typed text. The list lives in
# the field's own document under a per-backend random key and holds element
# references only: never a value.
_REGISTER_FILLED_FIELD_JS = (
    r"""(el, key) => {
    if (!el.matches("""
    + json.dumps(SUBMIT_BINDING_FIELD_SELECTOR)
    + r""")) return false;
    let fills = window[key];
    if (!Array.isArray(fills)) {
        fills = [];
        Object.defineProperty(window, key, {value: fills, configurable: true});
    }
    if (fills.indexOf(el) < 0) fills.push(el);
    // Each hidden control's value as typing starts, so a create-new form's
    // fingerprint can tell a token that rotates while the form is filled in.
    let hidden = window[key + '_hidden'];
    if (!(hidden instanceof WeakMap)) {
        hidden = new WeakMap();
        Object.defineProperty(
            window, key + '_hidden', {value: hidden, configurable: true});
    }
    for (const input of el.ownerDocument.querySelectorAll('input[type="hidden"]')) {
        if (!hidden.has(input)) hidden.set(input, String(input.value));
    }
    return true;
}"""
)

# Remember what a field holds once the run has finished typing into it, and
# whether that is exactly what the run typed, for a create-new form's identity
# check (openadapt_flow.ir.FormIdentity). A select holds what was typed when
# its chosen option's label is the typed text. A field that reformatted the
# typed text (a controlled input, a mask) does not. The WeakMap lives in the
# field's own document under a per-backend random key and is only compared in
# the page; no value is returned to Python.
_SNAPSHOT_FILLED_VALUE_JS = r"""(el, args) => {
    let values = window[args.key];
    if (!(values instanceof WeakMap)) {
        values = new WeakMap();
        Object.defineProperty(window, args.key, {value: values, configurable: true});
    }
    const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
    const value = ('value' in el) ? String(el.value) : String(el.innerText || '');
    let typed;
    if (el.localName === 'select') {
        const option = el.options[el.selectedIndex];
        typed = Boolean(option) && (
            typeof args.nativeValue === 'string'
                ? option.value === args.nativeValue && option.label === args.typed
                : clean(option.text) === clean(args.typed)
        );
    } else if ('value' in el) {
        typed = value === String(args.typed);
    } else {
        typed = clean(value) === clean(args.typed);
    }
    values.set(el, {value: value, typed: typed});
    return true;
}"""

# A create-new form's identity at a point: the submit-binding observation of
# the control there against the fields this run typed into, and how many of
# those fields in the control's form no longer hold what the run left in them
# (or were never snapshotted). Counts only: no value leaves the page.
_FORM_IDENTITY_AT_JS = (
    r"""(args) => {
    const hit = document.elementFromPoint(args.x, args.y);
    if (!hit) return null;
    const control = hit.closest("""
    + json.dumps(GUARDED_ACTIONABLE_SELECTOR)
    + r""");
    if (!control) return null;
    const observe = """
    + OBSERVE_SUBMIT_BINDING_JS
    + r""";
    const fills = Array.isArray(window[args.fillKey]) ? window[args.fillKey] : [];
    const out = observe(control, fills, window[args.fillKey + '_hidden']);
    const values = window[args.valueKey];
    const form = control.form || control.closest('form');
    let changed = 0;
    for (const field of fills) {
        if (!field || !field.isConnected || !form) continue;
        const owner = field.form || field.closest('form');
        if (owner !== form) continue;
        const now = ('value' in field) ? String(field.value)
            : String(field.innerText || '');
        const left = (values instanceof WeakMap) ? values.get(field) : null;
        if (!left || !left.typed || left.value !== now) changed += 1;
    }
    return {observation: out.observation, changed: changed};
}"""
)

# Before a create-new form's save: what the checked button would send (the
# address with its query, the method, and every field, from the form's
# controls, never from new FormData(), which runs the page's own formdata
# listeners). The wire check holds the save's request to exactly this.
_FORM_EXPECTED_JS = (
    r"""(args) => {
    const hit = document.elementFromPoint(args.x, args.y);
    const control = hit ? hit.closest("""
    + json.dumps(GUARDED_ACTIONABLE_SELECTOR)
    + r""") : null;
    const form = control ? (control.form || control.closest('form')) : null;
    if (!form) return null;
    const exempt = new Set(args.exempt || []);
    const expected_parts = () => {
        const pairs = [];
        for (const el of Array.from(form.elements)) {
            const name = el.name;
            if (!name || exempt.has(name)) continue;
            let disabled = false;
            try { disabled = el.matches(':disabled'); } catch (_) {}
            if (disabled) continue;
            const type = String(el.type || el.localName || '').toLowerCase();
            if (['submit', 'button', 'reset', 'image'].indexOf(type) >= 0) {
                if (el === control && type !== 'image') pairs.push([name, String(el.value)]);
                continue;
            }
            if (['fieldset', 'object', 'output'].indexOf(el.localName) >= 0) continue;
            if ((type === 'checkbox' || type === 'radio') && !el.checked) continue;
            if (type === 'file') {
                const files = Array.from(el.files || []);
                if (!files.length) pairs.push([name, 'file:']);
                for (const f of files) pairs.push([name, 'file:' + f.name]);
                continue;
            }
            if (el.localName === 'select') {
                for (const o of Array.from(el.selectedOptions)) pairs.push([name, String(o.value)]);
                continue;
            }
            pairs.push([name, String(el.value)]);
        }
        // Named controls must not replace the native destination or method.
        const formValue = (name) => Object.getOwnPropertyDescriptor(
            document.defaultView.HTMLFormElement.prototype, name).get.call(form);
        const target = control.hasAttribute('formaction')
            ? control.formAction : formValue('action');
        let address = String(target);
        const query = [];
        try {
            const url = new URL(target, document.baseURI);
            address = url.origin + url.pathname;
            for (const [k, v] of url.searchParams) if (!exempt.has('?' + k)) query.push([k, v]);
        } catch (_) {}
        const method = String((control.hasAttribute('formmethod')
            ? control.formMethod : formValue('method')) || 'get').toLowerCase();
        const order = (x, y) => (x[0] + '\u0000' + x[1]) < (y[0] + '\u0000' + y[1]) ? -1 : 1;
        pairs.sort(order);
        query.sort(order);
        return {address, query, method, pairs};
    };
    return expected_parts();
}"""
)


# Page-structure identity of a FORM FIELD that sits in no record row.
#
# A data-entry form (most CRUD screens) lays its
# fields out in label/control groups (``.form-group.row`` and the like), not
# table rows, so the row rule above abstains and identity used to fall to the
# OCR band read across the field's visual row. This mirrors that band in the
# DOM: the nearest small ancestor group that carries label text, rendered as
# its label text plus the CURRENT VALUE of every OTHER control in the group
# (the field values typed earlier in the run, which the OCR band also reads),
# with the clicked control itself excluded (its own value is about to be
# overwritten; that is mutable evidence, exactly like the OCR band's excluded
# target crop). Select controls contribute only their selected option, never
# the option list. Password and hidden inputs contribute nothing. Returns null
# when the hit is not a form control or no bounded labeled group exists, so
# identity stays on the OCR tier.
_FIELD_GROUP_IDENTITY_JS = r"""(hit) => {
    const clean = (value) => (value || '').replace(/\s+/g, ' ').trim();
    const CONTROLS = 'input, select, textarea';
    const target = hit && hit.closest ? hit.closest(CONTROLS) : null;
    if (!target) return null;
    const tType = (target.getAttribute('type') || '').toLowerCase();
    if (['hidden', 'password', 'submit', 'button', 'reset', 'image']
            .includes(tType)) {
        return null;
    }
    const render = (group) => {
        const originals = Array.from(group.querySelectorAll(CONTROLS));
        const clone = group.cloneNode(true);
        const copies = Array.from(clone.querySelectorAll(CONTROLS));
        if (copies.length !== originals.length) return null;
        for (let i = 0; i < originals.length; i += 1) {
            const el = originals[i];
            const type = (el.getAttribute('type') || '').toLowerCase();
            let text = '';
            if (el === target || type === 'hidden' || type === 'password') {
                text = '';
            } else if (el.localName === 'select') {
                const opt = el.selectedOptions && el.selectedOptions[0];
                text = opt ? clean(opt.textContent) : '';
            } else if (type === 'checkbox' || type === 'radio') {
                text = el.checked ? '[x]' : '[ ]';
            } else if (typeof el.value === 'string') {
                text = el.value;
            }
            copies[i].replaceWith(document.createTextNode(' ' + text + ' '));
        }
        for (const junk of clone.querySelectorAll('script, style, template')) {
            junk.remove();
        }
        return clean(clone.textContent);
    };
    const labelText = (group) => {
        const clone = group.cloneNode(true);
        for (const c of clone.querySelectorAll(
                CONTROLS + ', script, style, template, option')) {
            c.remove();
        }
        return clean(clone.textContent);
    };
    let cursor = target.parentElement;
    for (let depth = 0; cursor && depth < 4; depth += 1) {
        const tag = cursor.localName;
        if (tag === 'body' || tag === 'html' || tag === 'form' ||
                tag === 'fieldset') {
            return null;
        }
        if (cursor.querySelectorAll(CONTROLS).length > 8) return null;
        if (labelText(cursor)) {
            const identity = render(cursor);
            return identity && identity.length <= 512 ? identity : null;
        }
        cursor = cursor.parentElement;
    }
    return null;
}"""

# Visible-text candidates in ONE document: the deepest elements whose RENDERED
# text (innerText: display/visibility-aware) contains the normalized target,
# that are not transparent and intersect this document's viewport. Returns
# the frame-local center of each candidate's visible box. The caller still
# hit-tests every candidate through the real frame chain (occlusion, clipping
# by the parent frame) before believing it.
#: The post-save view of one frame (see :meth:`PlaywrightBackend.post_save_view`).
_POST_SAVE_VIEW_JS = r"""
() => {
  const body = document.body;
  if (!body) return null;
  const STATUS = /banner|toast|snack|alert|notice|notif|flash/i;
  const ERROR = /error|invalid/i;
  const cls = (e) => (typeof e.className === 'string' ? e.className : '');
  const vw = window.innerWidth, vh = window.innerHeight;
  const onScreen = (r) => r.width > 0 && r.height > 0 && r.bottom > 0 && r.right > 0 && r.top < vh && r.left < vw;
  const shown = (e) => {
    if (!e || !e.isConnected) return false;
    if (typeof e.checkVisibility === 'function'
        && !e.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) return false;
    return onScreen(e.getBoundingClientRect());
  };
  const isStatus = (e) => {
    const role = (e.getAttribute('role') || '').toLowerCase();
    return ['alert', 'status', 'log', 'alertdialog'].includes(role)
      || e.hasAttribute('aria-live') || STATUS.test(e.id || '') || STATUS.test(cls(e));
  };
  const inside = (e, stop, test) => {
    for (let p = e; p && p !== stop && p !== body; p = p.parentElement) if (test(p)) return true;
    return false;
  };
  const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'OPTION', 'SELECT', 'TEXTAREA', 'INPUT', 'BUTTON']);
  const norm = (t) => (t || '').replace(/\s+/g, ' ').trim();
  // A text node a person sees: rendered, opaque, on screen, not covered at
  // its center, and not inside a control, editable content or a status
  // region (below ``root``).
  const seen = (n, root) => {
    const el = n.parentElement;
    if (!el) return false;
    if (inside(el, root, (p) => SKIP.has(p.tagName) || p.isContentEditable || isStatus(p))) return false;
    if (!shown(el)) return false;
    const range = document.createRange();
    range.selectNodeContents(n);
    const r = range.getBoundingClientRect();
    if (!onScreen(r)) return false;
    const hit = document.elementFromPoint(
      Math.min(Math.max(r.left + r.width / 2, 0), vw - 1),
      Math.min(Math.max(r.top + r.height / 2, 0), vh - 1));
    return !!hit && (hit === el || el.contains(hit) || hit.contains(el));
  };
  const isBlock = (e) => {
    const d = getComputedStyle(e).display;
    return d !== 'inline' && d !== 'contents' && d !== 'none';
  };
  // The lines of ``root``'s visible text, as rendered: whitespace collapses
  // unless the element keeps it, and a <br> or a block starts a new line.
  const linesOf = (root, skipNested) => {
    const out = [''];
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT, {
      acceptNode: (node) => {
        if (node.nodeType === 1) {
          if (node !== root && skipNested && skipNested(node)) return NodeFilter.FILTER_REJECT;
          return NodeFilter.FILTER_ACCEPT;
        }
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      if (n.nodeType === 1) {
        if (n.tagName === 'BR' || isBlock(n)) out.push('');
        continue;
      }
      if (!norm(n.textContent)) {
        // Whitespace between inline elements is a space a person sees.
        if (n.parentElement && shown(n.parentElement)) out[out.length - 1] += ' ';
        continue;
      }
      if (!seen(n, root)) continue;
      const ws = getComputedStyle(n.parentElement).whiteSpace || '';
      const text = ws.startsWith('pre') || ws === 'break-spaces' ? n.textContent : n.textContent.replace(/\s+/g, ' ');
      const parts = text.split('\n');
      out[out.length - 1] += parts[0];
      for (const part of parts.slice(1)) out.push(part);
    }
    return out.map(norm).filter(Boolean);
  };
  const records = [];
  for (const text of linesOf(body, (e) => e.tagName === 'TABLE' || e.tagName === 'DL' || isStatus(e))) {
    records.push({ kind: 'line', text });
  }
  const cellText = (c) => (isStatus(c) ? '' : linesOf(c).join(' '));
  for (const table of body.querySelectorAll('table')) {
    if (!shown(table) || inside(table, null, isStatus)) continue;
    const rows = [...table.rows];
    // A cell that spans rows shifts the columns of the rows below it.
    if (rows.some((row) => [...row.cells].some((c) => (c.rowSpan || 1) > 1))) continue;
    const head = table.tHead && table.tHead.rows[0] ? table.tHead.rows[0] : rows[0];
    if (!head) continue;
    if (rows.length === 1) {
      // A table with one row has no header to pair with: its cells are lines.
      for (const c of head.cells) {
        const text = cellText(c);
        if (text) records.push({ kind: 'line', text });
      }
      continue;
    }
    const heads = [];
    for (const c of head.cells) {
      for (let k = 0; k < (c.colSpan || 1); k++) heads.push(cellText(c));
    }
    for (const row of rows) {
      if (row === head || !shown(row)) continue;
      const pairs = [];
      let col = 0;
      for (const c of row.cells) {
        const span = c.colSpan || 1;
        if (span === 1 && heads[col]) pairs.push([heads[col], cellText(c)]);
        col += span;
      }
      if (pairs.length) records.push({ kind: 'row', pairs });
    }
  }
  for (const dl of body.querySelectorAll('dl')) {
    if (!shown(dl) || inside(dl, null, isStatus)) continue;
    const pairs = [];
    for (const dt of dl.querySelectorAll('dt')) {
      const dd = dt.nextElementSibling;
      if (dd && dd.tagName === 'DD') pairs.push([cellText(dt), cellText(dd)]);
    }
    if (pairs.length) records.push({ kind: 'dl', pairs });
  }
  const statusTexts = [...body.querySelectorAll('*')]
    .filter((e) => isStatus(e) && shown(e) && !inside(e.parentElement || body, null, isStatus))
    .map((e) => norm(e.innerText)).filter(Boolean);
  const errorTexts = [...body.querySelectorAll('*')].filter((e) => shown(e) && (
    (e.getAttribute('role') || '').toLowerCase() === 'alert' || ERROR.test(e.id || '') || ERROR.test(cls(e))))
    .map((e) => norm(e.innerText)).filter(Boolean);
  const invalid = [...body.querySelectorAll('[aria-invalid="true"]')].filter(shown).length;
  // A control's key: its id, name or label when it has one (stable when
  // other controls appear), else its element path.
  const keyOf = (e) => {
    const form = e.form ? [...document.forms].indexOf(e.form) : -1;
    if (e.id) return e.tagName + '#' + e.id;
    const named = e.getAttribute('name') || e.getAttribute('aria-label');
    if (named) return e.tagName + '|' + form + '|' + named;
    const parts = [];
    for (let p = e; p && p !== body; p = p.parentElement) {
      const sib = p.parentElement ? [...p.parentElement.children].filter((c) => c.tagName === p.tagName) : [p];
      parts.unshift(p.tagName + ':' + sib.indexOf(p));
    }
    return parts.join('/');
  };
  const editables = [];
  for (const e of body.querySelectorAll('input, textarea, select, [contenteditable]')) {
    if (!shown(e)) continue;
    let value = null;
    if (e.tagName === 'INPUT') {
      const t = (e.getAttribute('type') || 'text').toLowerCase();
      if (['hidden', 'password', 'checkbox', 'radio', 'submit', 'button', 'reset', 'image', 'file'].includes(t)) continue;
      if (e.readOnly || e.disabled) continue;
      value = e.value || '';
    } else if (e.tagName === 'TEXTAREA') {
      if (e.readOnly || e.disabled) continue;
      value = e.value || '';
    } else if (e.tagName === 'SELECT') {
      if (e.disabled) continue;
      const o = e.selectedOptions && e.selectedOptions[0];
      value = o ? (o.text || o.value || '') : '';
    } else if (e.isContentEditable) {
      value = e.innerText || '';
    } else {
      continue;
    }
    editables.push({ key: keyOf(e), value: norm(value), rich: e.isContentEditable === true });
  }
  return { records, status_texts: statusTexts, error_texts: errorTexts,
           invalid_controls: invalid, editables };
}
"""

_VISIBLE_TEXT_CANDIDATES_JS = r"""(target) => {
    // Recorded texts come from OCR, which drops spaces and misreads
    // punctuation ("October-2026-" for "October 2026"): keep letters and
    // digits, and keep a separator (. , - / : +) only where it is part of a
    // number (a digit follows and no letter precedes), so "1,000" never
    // matches "100,0" and "-5" never matches "5".
    const norm = (v) => {
        const t = (v || '').toLowerCase();
        let out = '';
        for (let i = 0; i < t.length; i += 1) {
            const c = t[i];
            if (/[\p{L}\p{N}]/u.test(c)) { out += c; continue; }
            if (/[.,\-\/:+]/.test(c) && /\p{N}/u.test(t[i + 1] || '')
                && !/\p{L}/u.test(t[i - 1] || '')) out += c;
        }
        return out;
    };
    const want = norm(target);
    if (!want || !document.body) return [];
    const out = [];
    const vw = window.innerWidth, vh = window.innerHeight;
    const opaque = (el) => {
        for (let c = el; c && c.nodeType === 1; c = c.parentElement) {
            const s = getComputedStyle(c);
            if (s.visibility === 'hidden' || s.display === 'none') return false;
            if (parseFloat(s.opacity) < 0.1) return false;
        }
        const s = getComputedStyle(el);
        const m = /rgba?\(([^)]+)\)/.exec(s.color || '');
        if (m) {
            const parts = m[1].split(',').map((x) => parseFloat(x));
            if (parts.length === 4 && parts[3] < 0.1) return false;
        }
        return parseFloat(s.fontSize) >= 6;
    };
    // textContent is the cheap test; rendered text (innerText) also counts,
    // because hidden option lists (a date picker's month menu) interleave
    // their text into textContent but not into what is shown.
    const has = (el) => norm(el.textContent).includes(want)
        || norm(el.innerText).includes(want);
    const visit = (el) => {
        if (!has(el)) return;
        let deeper = false;
        for (const child of el.children) {
            if (has(child)) { deeper = true; visit(child); }
        }
        if (deeper || out.length >= 8) return;
        if (!norm(el.innerText).includes(want)) return;
        if (!opaque(el)) return;
        for (const r of el.getClientRects()) {
            const x0 = Math.max(0, r.left), y0 = Math.max(0, r.top);
            const x1 = Math.min(vw, r.right), y1 = Math.min(vh, r.bottom);
            if (x1 - x0 < 2 || y1 - y0 < 2) continue;
            out.push([(x0 + x1) / 2, (y0 + y1) / 2]);
            break;
        }
    };
    visit(document.body);
    return out;
}"""

# At a hit-tested point: is the topmost element (or an ancestor) the one whose
# rendered text contains the target? Proves the text is not covered.
# Is the focused element (through same-origin frames) an ordinary text field?
# Ordinary: <textarea>, or <input> of a plain text type, editable, and not an
# autocomplete/combobox widget (those react to individual keys).
_FOCUSED_PLAIN_TEXT_JS = r"""() => {
    let el = document.activeElement;
    for (let i = 0; i < 8 && el && el.tagName === 'IFRAME'; i += 1) {
        let doc = null;
        try { doc = el.contentDocument; } catch (e) { return false; }
        if (!doc) return false;
        el = doc.activeElement;
    }
    if (!el || el.readOnly || el.disabled || el.isContentEditable) return false;
    const role = (el.getAttribute('role') || '').toLowerCase();
    const auto = (el.getAttribute('aria-autocomplete') || '').toLowerCase();
    if (role === 'combobox' || (auto && auto !== 'none') || el.hasAttribute('list')) return false;
    if (el.tagName === 'TEXTAREA') return true;
    if (el.tagName !== 'INPUT') return false;
    const t = (el.getAttribute('type') || 'text').toLowerCase();
    return ['text', 'email', 'tel', 'search', 'url'].includes(t);
}"""

#: An ISO calendar date, the value a native ``<input type=date>`` holds.
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
#: Is the element an editable native date input?
_IS_DATE_INPUT_JS = (
    "e => e.tagName === 'INPUT' && e.type === 'date' && !e.readOnly && !e.disabled"
)
#: The focused element, through open shadow roots (frames are walked in Python).
_ACTIVE_ELEMENT_JS = """() => {
    let e = document.activeElement;
    while (e && e.shadowRoot && e.shadowRoot.activeElement) {
        e = e.shadowRoot.activeElement;
    }
    return e;
}"""


def _is_iso_date(text: str) -> bool:
    """True for a real calendar date written ``YYYY-MM-DD`` in ASCII digits."""

    if not _ISO_DATE.fullmatch(text or ""):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _fill_iso_date(target: Any, text: str) -> bool:
    """Set an ISO date (``YYYY-MM-DD``) into a native ``<input type=date>``.

    Chromium splits a date input into locale-ordered segments that a typed
    string can't fill: ``-`` doesn't move to the next segment, and the year
    segment takes six digits. ``fill`` takes the ISO value whatever the
    locale and fires ``input`` and ``change`` (no key events). ``target`` is
    an element handle; the check and the fill run on that one element.
    Returns ``False``, with nothing delivered, when ``text`` isn't a real ISO
    date or the target isn't an editable date input. Once it is, a failed
    ``fill`` raises rather than falling back to typing.
    """

    if not _is_iso_date(text):
        return False
    if target.evaluate(_IS_DATE_INPUT_JS) is not True:
        return False
    target.fill(text, timeout=1000)
    return True


_TEXT_AT_POINT_JS = r"""([px, py, target]) => {
    // Recorded texts come from OCR, which drops spaces and misreads
    // punctuation ("October-2026-" for "October 2026"): keep letters and
    // digits, and keep a separator (. , - / : +) only where it is part of a
    // number (a digit follows and no letter precedes), so "1,000" never
    // matches "100,0" and "-5" never matches "5".
    const norm = (v) => {
        const t = (v || '').toLowerCase();
        let out = '';
        for (let i = 0; i < t.length; i += 1) {
            const c = t[i];
            if (/[\p{L}\p{N}]/u.test(c)) { out += c; continue; }
            if (/[.,\-\/:+]/.test(c) && /\p{N}/u.test(t[i + 1] || '')
                && !/\p{L}/u.test(t[i - 1] || '')) out += c;
        }
        return out;
    };
    const want = norm(target);
    // The topmost element at the point, or one of its ancestors, must be a
    // DEEPEST holder of the text (no child holds it too). Climbing to a big
    // container that merely contains the text elsewhere does not count.
    let el = document.elementFromPoint(px, py);
    for (let i = 0; el && i < 6; i += 1, el = el.parentElement) {
        if (!norm(el.innerText).includes(want)) continue;
        for (const child of el.children) {
            if (norm(child.textContent).includes(want)) return false;
        }
        return true;
    }
    return false;
}"""

_FOCUSED_SELECT_AT_JS = r"""([px, py]) => {
    const hit = document.elementFromPoint(px, py);
    const sel = hit && hit.closest ? hit.closest('select') : null;
    if (!sel || sel !== document.activeElement) return null;
    const opt = sel.selectedOptions && sel.selectedOptions[0];
    return opt ? (opt.label || opt.textContent || '') : null;
}"""

_STRUCTURED_TEXT_AT_JS = (
    r"""([px, py]) => {
    const el = document.elementFromPoint(px, py);
    if (!el) return null;
    const describe = """
    + _DESCRIBE_TARGET_JS
    + r""";
    const rowIdentity = describe(el).rowIdentity;
    if (rowIdentity) return rowIdentity;
    const fieldGroupIdentity = """
    + _FIELD_GROUP_IDENTITY_JS
    + r""";
    return fieldGroupIdentity(el);
}"""
)

# The stable record id a row carries in the DOM: app-owned ``data-*`` id
# attributes on the target, its ancestors up to the row, and the row, plus the
# path and id-like query parameters of the row's link. Index-like attribute
# names, and values that are only the row's position, are left out: a key that
# moves with the row would point at whichever record now sits there. Null when
# the row exposes no such id.
_RECORD_KEY_JS = r"""(row, node) => {
    const ID_NAME = /^data-(?:[a-z0-9_-]*-)?(?:id|key|uid|uuid|guid|mrn|pid|record|recordid)$/i;
    const POSITIONAL = /(?:index|idx|position|pos|order|rank|seq)/i;
    const parent = row.parentElement;
    const index = parent ? Array.prototype.indexOf.call(parent.children, row) : -1;
    // Mirror of identity_census.positional_id: an id that names a position
    // (row-3, r3c2, item_12, the row's own index) moves with the row.
    const WORDS = 'row|item|idx|index|cell|col|column|line|pos|position|listviewitem|node|child';
    const POSITION_TOKEN = new RegExp('^(?:(?:' + WORDS + ')\\d+|r\\d+c\\d+)$', 'i');
    const POSITION_WORD = new RegExp('^(?:' + WORDS + '|r|c)$', 'i');
    const positional = (value) => {
        const tokens = value.split(/[^A-Za-z0-9]+/).filter(Boolean);
        if (tokens.some((t) => POSITION_TOKEN.test(t))) return true;
        for (let i = 0; i + 1 < tokens.length; i += 1) {
            if (POSITION_WORD.test(tokens[i]) && /^\d+$/.test(tokens[i + 1])) return true;
        }
        if (tokens.length > 1 && tokens.every((t) => /^\d{1,3}$/.test(t))) return true;
        const m = /^\D*(\d+)\D*$/.exec(value);
        if (!m) return false;
        const n = Number(m[1]);
        return n === index || n === index + 1;
    };
    const parts = [];
    let cursor = node;
    for (let depth = 0; cursor && depth < 12; depth += 1) {
        for (const attr of Array.from(cursor.attributes || [])) {
            const name = attr.name.toLowerCase();
            if (name.startsWith('data-openadapt-actuation-')) continue;
            if (name !== 'data-openadapt-record' &&
                    (!ID_NAME.test(name) || POSITIONAL.test(name))) continue;
            const value = (attr.value || '').trim();
            if (!value || value.length > 256 || positional(value)) continue;
            parts.push(name + '=' + value);
        }
        if (cursor === row) break;
        cursor = cursor.parentElement;
    }
    let link = node.closest('a[href]');
    if (!link || !row.contains(link)) {
        const links = row.querySelectorAll('a[href]');
        link = row.matches('a[href]') ? row : (links.length === 1 ? links[0] : null);
    }
    if (link) {
        try {
            const url = new URL(link.getAttribute('href'), location.href);
            if (url.protocol === 'http:' || url.protocol === 'https:') {
                const ids = [];
                for (const [k, v] of url.searchParams) {
                    if (/(?:^|[_-])(?:id|key|uid|uuid|guid|mrn|pid)$/i.test(k) ||
                            /^(?:id|pid|mrn)$/i.test(k)) ids.push(k + '=' + v);
                }
                ids.sort();
                // A link back to this same document ("#", "#top") names no
                // record, even when the page's own URL carries ids.
                const sameDocument = url.origin === location.origin &&
                    url.pathname === location.pathname && url.search === location.search;
                const fragmentOnly = sameDocument && (!url.hash || url.hash === '#' ||
                    url.hash === location.hash);
                const value = url.pathname + (ids.length ? '?' + ids.join('&') : '') + url.hash;
                if (!fragmentOnly && !(sameDocument && !url.hash) &&
                        value.length <= 512 && !positional(value)) {
                    parts.push('href=' + value);
                }
            }
        } catch (e) {}
    }
    if (!parts.length) return null;
    return Array.from(new Set(parts)).sort().join('\n');
}"""

# Every shown row like the one under the point, with each row's stable record
# id and position. Once the target's row level is known, the candidates are
# all children of that row's container that hold a control, whatever the
# control's label, case or opacity (shown-ness is judged on the row, never on
# a hover-revealed button). Each is compared on one key read the same way as
# the target's: its text without any control of the clicked control's tag,
# or, for a section header, the header's text without them. Exactly one match
# is the target. Filtering candidates is what lets a look-alike row escape the
# count, so the census filters as little as it can: over-counting fails
# closed. ``{row: false}`` when the point has no row identity; ``{row: true,
# uncountable: true}`` for a row no identity can be read from.
# ``label_repeats`` says whether other rows in the container hold a control.
_IDENTITY_CANDIDATES_AT_JS = (
    r"""([px, py, cap]) => {
    const el = document.elementFromPoint(px, py);
    if (!el) return null;
    const describe = """
    + _DESCRIBE_TARGET_JS
    + r""";
    const recordKey = """
    + _RECORD_KEY_JS
    + r""";
"""
    + _REPEATED_ROW_HELPERS_JS
    + r"""
    const target = describe(el);
    if (target.rowUncountable) return {row: true, uncountable: true};
    if (!target.rowIdentity || !target.row) return {row: false};
    const row = target.row;
    // Compare at the identity's outermost level: the row, or the card a
    // nested row's identity was combined with.
    const level = target.scope || row;
    const shown = (node) => {
        if (!node.isConnected) return false;
        if (typeof node.checkVisibility === 'function') {
            return node.checkVisibility({visibilityProperty: true});
        }
        if (!node.getClientRects().length) return false;
        return window.getComputedStyle(node).visibility !== 'hidden';
    };
    const control = el.closest(CONTROL);
    const tag = control ? control.tagName : null;
    const ownCell = el.closest('td, th, [role="cell"], [role="gridcell"]');
    const cellIndex = ownCell && ownCell.parentElement === row && level === row
        ? Array.prototype.indexOf.call(row.children, ownCell) : -1;
    // Text of a part with its index-th control of the clicked tag removed.
    const textMinus = (part, index) => {
        const clone = part.cloneNode(true);
        const drop = clone.getElementsByTagName(tag)[index];
        if (drop) drop.remove();
        return cleanText(clone.textContent);
    };
    const partOf = (candidate) => {
        if (target.mode !== 'header') return candidate;
        const header = headerOf(candidate);
        return header ? header[0] : null;
    };
    // The target's key leaves out only the clicked control, as its identity
    // does. A candidate matches when leaving out ONE of its own controls of
    // that tag gives the same key: a look-alike whose action reads "Resume"
    // still matches, and a row whose name is a link keeps its name.
    const targetPart = partOf(level);
    let targetKey;
    if (tag && targetPart) {
        const index = Array.prototype.indexOf.call(
            targetPart.getElementsByTagName(tag), control);
        targetKey = index >= 0 ? textMinus(targetPart, index) : textOf(targetPart);
    } else if (cellIndex >= 0) {
        const clone = level.cloneNode(true);
        const cell = clone.children[cellIndex];
        if (cell) cell.remove();
        targetKey = cleanText(clone.textContent);
    } else {
        targetKey = targetPart ? textOf(targetPart) : null;
    }
    const matchOf = (candidate) => {
        const part = partOf(candidate);
        if (!part || targetKey === null) return null;
        if (tag) {
            const controls = part.getElementsByTagName(tag);
            if (!controls.length || textOf(part).length < targetKey.length) return null;
            for (let index = 0; index < controls.length; index += 1) {
                if (textMinus(part, index) === targetKey) return controls[index];
            }
            return null;
        }
        if (cellIndex >= 0) {
            const clone = candidate.cloneNode(true);
            const cell = clone.children[cellIndex];
            if (cell) cell.remove();
            return cleanText(clone.textContent) === targetKey ? candidate : null;
        }
        return textOf(part) === targetKey ? candidate : null;
    };
    const holdsControl = (candidate) =>
        candidate.matches(CONTROL) || candidate.querySelector(CONTROL) !== null;
    const container = level.parentElement;
    const siblings = container ? Array.from(container.children) : [level];
    // Candidates: the container's children, and everything like the row
    // across the page (another tbody, another group, a second list).
    const pageWide = target.repeated || level !== row
        ? Array.from(document.getElementsByTagName(level.tagName)).filter(
            (candidate) => !tag || candidate.getElementsByTagName(tag).length > 0)
        : Array.from(document.querySelectorAll('tr, [role="row"], li, [role="listitem"]'));
    const dialog = el.closest(
        'dialog:modal, [aria-modal="true"], [role="alertdialog"], .modal.show'
    );
    const pool = new Set(siblings.concat(pageWide).filter(
        (candidate) => !dialog || dialog.contains(candidate)
    ));
    const result = {
        record_key: recordKey(row, el),
        incomplete: pool.size > cap,
        label_repeats: false,
        candidates: [],
    };
    if (result.incomplete) return result;
    const found = [[level, el]];
    for (const candidate of pool) {
        if (candidate === level || candidate.contains(level) || level.contains(candidate)) {
            continue;
        }
        if (control && !holdsControl(candidate)) continue;
        if (!shown(candidate)) continue;
        const hit = matchOf(candidate);
        if (hit) found.push([candidate, hit]);
    }
    let withControls = 0;
    for (const candidate of siblings) {
        if ((!control || holdsControl(candidate)) && (candidate === level || shown(candidate))) {
            withControls += 1;
        }
    }
    result.label_repeats = withControls >= 2;
    const levelRect = level.getBoundingClientRect();
    for (const [candidate, hit] of found) {
        const rect = candidate.getBoundingClientRect();
        result.candidates.push({
            self: candidate === level,
            record_key: candidate === level ? result.record_key : recordKey(candidate, hit),
            dx: rect.x - levelRect.x,
            dy: rect.y - levelRect.y,
        });
    }
    return result;
}"""
)

# Rows scanned by the candidate census before it gives up. A document with
# more rows than this reports ``incomplete`` and the runtime cannot prove the
# target unique.
IDENTITY_CANDIDATE_ROW_CAP = 5000

_GUARD_CONTAINS_POINT_JS = r"""(el, point) => {
    const [px, py] = point;
    const hit = document.elementFromPoint(px, py);
    return Boolean(hit && (hit === el || el.contains(hit)));
}"""

_CONTEXT_CURRENT_JS = r"""(entry) => {
    const metaName = {
        session: 'openadapt-session-identity',
        workflow_state: 'openadapt-workflow-state',
    };
    for (const [kind, expected] of Object.entries(entry.context || {})) {
        if (kind === 'application') {
            let url;
            try {
                url = new URL(window.location.href);
            } catch (_) {
                return false;
            }
            let hostname = url.hostname.toLowerCase().replace(/\.+$/, '');
            if (!hostname) return false;
            const rendered = hostname.includes(':')
                ? '[' + hostname + ']'
                : hostname;
            const defaultPort =
                (url.protocol === 'http:' && url.port === '80') ||
                (url.protocol === 'https:' && url.port === '443');
            const observed = url.protocol.slice(0, -1) + '://' + rendered +
                (url.port && !defaultPort ? ':' + url.port : '');
            if (observed !== expected) return false;
            continue;
        }
        const name = metaName[kind];
        if (!name) return false;
        const markers = document.querySelectorAll(
            'head > meta[name="' + name + '"]'
        );
        if (markers.length !== 1 ||
                markers[0].getAttribute('content') !== expected) {
            return false;
        }
    }
    return true;
}"""

_GUARD_CURRENT_JS = (
    "(el, args) => { const describe = "
    + _DESCRIBE_TARGET_JS
    + "; const contextCurrent = "
    + _CONTEXT_CURRENT_JS
    + "; const observeSubmitBinding = "
    + OBSERVE_SUBMIT_BINDING_JS
    + r""";
    const tokenMap = window[args.storeKey];
    const entry = tokenMap instanceof Map ? tokenMap.get(args.token) : null;
    // A lease armed by a submit binding stays valid only while the element
    // still yields the exact binding observation verified at arm time.
    const bindingCurrent = () => {
        if (!entry.submitBinding) return true;
        const fills = window[entry.submitBinding.fillKey];
        return observeSubmitBinding(
            el, Array.isArray(fills) ? fills : []
        ).canon === entry.submitBinding.expected;
    };
    return Boolean(
        entry && entry.el === el &&
        el.getAttribute(args.tokenAttribute) === args.token &&
        (!args.requireFocused || document.activeElement === el) &&
        contextCurrent(entry) &&
        entry.descriptor === describe(el).descriptor &&
        bindingCurrent()
    );
}"""
)

# Native selection is a fixed semantic operation, never arbitrary supplied JS.
# Its guard and option census are checked in the same JS task as the setter.
_NATIVE_SELECT_STATE_JS = r"""(el, requireFocused = true) => {
    if (!(el instanceof HTMLSelectElement) || !el.isConnected ||
            el.multiple || el.size > 1 || el.matches(':disabled') ||
            el.options.length < 1 || el.options.length > 2048) return null;
    for (let node = el; node; node = node.parentElement) {
        const style = getComputedStyle(node);
        if (style.display === 'none' || style.visibility !== 'visible' ||
                Number(style.opacity) === 0 || node.inert) return null;
    }
    const rect = el.getBoundingClientRect();
    const x = rect.x + rect.width / 2, y = rect.y + rect.height / 2;
    if (rect.width <= 0 || rect.height <= 0 || x < 0 || y < 0 ||
            x >= innerWidth || y >= innerHeight ||
            document.elementFromPoint(x, y) !== el ||
            (requireFocused && document.activeElement !== el)) return null;
    const options = Array.from(el.options, option => ({
        value: option.value,
        label: option.label,
        disabled: option.disabled ||
            (option.parentElement instanceof HTMLOptGroupElement &&
             option.parentElement.disabled),
    }));
    if (options.some(o => o.value.length > 512 || o.label.length > 512)) return null;
    if (el.selectedOptions.length !== 1) return null;
    const selected = el.selectedOptions[0];
    return {value: selected.value, label: selected.label, options};
}"""

_NATIVE_SELECT_CURRENT_JS = (
    "(el, args) => { const current = "
    + _GUARD_CURRENT_JS
    + "; const state = "
    + _NATIVE_SELECT_STATE_JS
    + "; const contextCurrent = (window, document) => { const check = "
    + _CONTEXT_CURRENT_JS
    + r"""; return check({context: args.context || {}}); };
    const requireFocused = args.requireFocused !== false;
    if (!current(el, {...args, requireFocused})) return null;
    if (args.requireOriginalFocus) {
        const entry = window[args.storeKey]?.get(args.token);
        if (!entry || entry.nativeFocusChanged || !entry.nativeFocus ||
                !entry.nativeFocus.every(item =>
                    item.win.document.activeElement === item.active)) return null;
    }
    const matches = document.querySelectorAll(args.selector);
    if (matches.length !== 1 || matches[0] !== el) return null;
    const observed = state(el, requireFocused);
    if (!observed || JSON.stringify(observed.options) !==
            JSON.stringify(args.options)) return null;
    // Re-prove the ancestor frame hit chain synchronously. Cross-origin
    // ancestors cannot supply this proof and therefore refuse selection.
    try {
        let win = window;
        const rect = el.getBoundingClientRect();
        let x = rect.x + rect.width / 2, y = rect.y + rect.height / 2;
        for (let i = args.framePath.length - 1; i >= 0; i--) {
            const frame = win.frameElement;
            const parent = win.parent;
            if (!frame || parent === win ||
                    (requireFocused && parent.document.activeElement !== frame)) return null;
            const candidates = parent.document.querySelectorAll(args.framePath[i]);
            if (candidates.length !== 1 || candidates[0] !== frame) return null;
            for (let node = frame; node; node = node.parentElement) {
                const style = parent.getComputedStyle(node);
                if (style.transform !== 'none' || style.display === 'none' ||
                        style.visibility !== 'visible' ||
                        Number(style.opacity) === 0 || node.inert) return null;
            }
            const box = frame.getBoundingClientRect();
            x += box.x + frame.clientLeft;
            y += box.y + frame.clientTop;
            if (parent.document.elementFromPoint(x, y) !== frame) return null;
            win = parent;
        }
        if (win !== win.top || !contextCurrent(win, win.document)) return null;
    } catch (_) { return null; }
    return observed;
}"""
)

_NATIVE_SELECT_DELIVER_JS = (
    "(el, args) => { const current = "
    + _NATIVE_SELECT_CURRENT_JS
    + "; const register = "
    + _REGISTER_FILLED_FIELD_JS
    + "; const snapshot = "
    + _SNAPSHOT_FILLED_VALUE_JS
    + r""";
    const before = current(el, {...args, requireFocused: false, requireOriginalFocus: true});
    if (!before) return {status: 'refused'};
    const chosen = before.options.filter(o => o.value === args.value);
    if (chosen.length !== 1 || chosen[0].label !== args.label ||
            chosen[0].disabled) return {status: 'refused'};
    const setter = Object.getOwnPropertyDescriptor(
        HTMLSelectElement.prototype, 'value').set;
    let focusLost = false;
    const focusDocuments = [];
    const invalidateFocus = () => {
        focusLost = true;
        const entry = window[args.storeKey]?.get(args.token);
        if (entry && entry.invalidate) entry.invalidate();
    };
    el.addEventListener('blur', invalidateFocus, true);
    try {
        if (!register(el, args.fillKey)) return {status: 'refused'};
        const entry = window[args.storeKey]?.get(args.token);
        if (entry?.stopNativeFocusTracking) entry.stopNativeFocusTracking();
        if (document.activeElement !== el) el.focus({preventScroll: true});
        // Focus itself delivers an event. If its handler changes the target,
        // stop before setting a value and report that delivery is uncertain.
        const focused = !focusLost && current(el, args);
        if (!focused || focused.value !== before.value || focused.label !== before.label) {
            return {status: 'uncertain'};
        }
        // The intended focus transition is complete. From here, losing
        // focus anywhere in the frame chain permanently invalidates delivery,
        // even if the child document keeps its activeElement unchanged.
        for (const item of entry.nativeFocus) {
            const doc = item.win.document;
            doc.addEventListener('focusin', invalidateFocus, true);
            doc.addEventListener('focusout', invalidateFocus, true);
            focusDocuments.push(doc);
        }
        setter.call(el, args.value);
        const stillSelected = () => {
            const observed = !focusLost && current(el, args);
            return observed && observed.value === args.value &&
                observed.label === args.label;
        };
        if (!stillSelected()) return {status: 'uncertain'};
        el.dispatchEvent(new Event('input', {bubbles: true}));
        // Even a blur followed by refocus invalidates the retained proof.
        // Never send a later event after losing the original focus lease.
        if (!stillSelected()) return {status: 'uncertain'};
        el.dispatchEvent(new Event('change', {bubbles: true}));
        if (!stillSelected()) return {status: 'uncertain'};
        snapshot(el, {key: args.valueKey, typed: args.label, nativeValue: args.value});
        return {status: 'delivered'};
    } finally {
        el.removeEventListener('blur', invalidateFocus, true);
        for (const doc of focusDocuments) {
            doc.removeEventListener('focusin', invalidateFocus, true);
            doc.removeEventListener('focusout', invalidateFocus, true);
        }
    }
}"""
)

_NATIVE_SELECT_CAPTURE_JS = (
    "(el, args) => { const read = "
    + _NATIVE_SELECT_STATE_JS
    + "; const bind = "
    + _BIND_STRUCTURAL_TARGET_JS
    + "; const register = "
    + _REGISTER_FILLED_FIELD_JS
    + r""";
    const requireFocused = args.requireFocused !== false;
    const observed = read(el, requireFocused);
    if (!observed) return null;
    let selector = el.id ? '#' + CSS.escape(el.id) : null;
    if (!selector && el.name) selector = 'select[name="' + CSS.escape(el.name) + '"]';
    if (!selector) return null;
    const matches = document.querySelectorAll(selector);
    if (matches.length !== 1 || matches[0] !== el) return null;
    if (!bind(el, {...args, requireFocused, requireRowIdentity: false})) return null;
    register(el, args.fillKey);
    return {...observed, selector};
}"""
)

_NATIVE_SELECT_CAPTURE_AT_JS = (
    "args => { const capture = "
    + _NATIVE_SELECT_CAPTURE_JS
    + "; const el = document.elementFromPoint(args.x, args.y);"
    + " return el ? capture(el, {...args, requireFocused: false}) : null; }"
)

_NATIVE_SELECT_CONTINUE_JS = (
    "(el, args) => { const current = "
    + _NATIVE_SELECT_CURRENT_JS
    + r""";
    const observed = current(el, args);
    if (!observed || observed.value !== args.value || observed.label !== args.label) return false;
    const entry = window[args.storeKey]?.get(args.token);
    if (!entry || !entry.nativeFocus) return false;
    if (!entry.captureFocusArmed) {
        if (entry.stopNativeFocusTracking) entry.stopNativeFocusTracking();
        const invalidate = () => entry.invalidate();
        for (const item of entry.nativeFocus) {
            item.win.document.addEventListener('focusin', invalidate, true);
            item.win.document.addEventListener('focusout', invalidate, true);
        }
        entry.stopNativeFocusTracking = () => {
            for (const item of entry.nativeFocus) {
                item.win.document.removeEventListener('focusin', invalidate, true);
                item.win.document.removeEventListener('focusout', invalidate, true);
            }
        };
        entry.captureFocusArmed = true;
    }
    return true;
}"""
)

_NATIVE_SELECT_COMMIT_OBSERVATION_JS = (
    "(el, args) => { const current = "
    + _NATIVE_SELECT_CURRENT_JS
    + "; const snapshot = "
    + _SNAPSHOT_FILLED_VALUE_JS
    + r""";
    const observed = current(el, args);
    if (!observed || observed.value !== args.value || observed.label !== args.label) return null;
    snapshot(el, {key: args.valueKey, typed: args.label, nativeValue: args.value});
    return observed;
}"""
)

_BIND_CONTEXT_IDENTITY_JS = (
    r"""(args) => {
    const tokenMap = window[args.storeKey];
    if (!(tokenMap instanceof Map)) return true;
    const current = """
    + _CONTEXT_CURRENT_JS
    + r""";
    let valid = true;
    for (const entry of tokenMap.values()) {
        entry.context = entry.context || {};
        entry.context[args.kind] = args.value;
        if (!current(entry)) {
            valid = false;
            if (entry.invalidate) entry.invalidate();
            continue;
        }
        if (!entry.contextObserver && document.head) {
            entry.contextObserver = new MutationObserver(() => {
                if (!current(entry) && entry.invalidate) entry.invalidate();
            });
            entry.contextObserver.observe(document.head, {
                attributes: true,
                childList: true,
                subtree: true,
                attributeFilter: ['content', 'name'],
            });
        }
    }
    return valid;
}"""
)

_CLEAN_GUARD_JS = r"""(args) => {
    const tokenMap = window[args.storeKey];
    const entry = tokenMap instanceof Map ? tokenMap.get(args.token) : null;
    if (entry && entry.stopNativeFocusTracking) entry.stopNativeFocusTracking();
    if (entry && entry.observer) entry.observer.disconnect();
    if (entry && entry.contextObserver) entry.contextObserver.disconnect();
    if (entry && entry.focusListener && entry.el) {
        entry.el.removeEventListener('blur', entry.focusListener, true);
    }
    for (const candidate of document.querySelectorAll(
            '[' + args.tokenAttribute + ']')) {
        if (candidate.getAttribute(args.tokenAttribute) === args.token) {
            candidate.removeAttribute(args.tokenAttribute);
        }
    }
    if (tokenMap instanceof Map) tokenMap.delete(args.token);
}"""

_STRUCTURAL_LOCATOR_AT_JS = (
    r"""([px, py]) => {
    const el = document.elementFromPoint(px, py);
    if (!el) return null;
    const actionable = el.closest(
        'button, a[href], input, select, textarea,' +
        ' [role="button"], [role="link"], [role="menuitem"],' +
        ' [role="tab"], [role="option"], [onclick], [data-id]'
    ) || el;
    const tag = actionable.tagName.toLowerCase();
    let selector = null;
    const id = actionable.id;
    if (id && document.querySelectorAll(
            '#' + CSS.escape(id)).length === 1) {
        selector = '#' + CSS.escape(id);
    }
    // <input type=submit> and its kin are buttons named by their value,
    // as the accessibility tree (and get_by_role) names them.
    const inputType = (actionable.getAttribute('type') || '').toLowerCase();
    const inputButton = tag === 'input' &&
        ['submit', 'button', 'reset', 'image'].includes(inputType);
    let role = actionable.getAttribute('role');
    if (!role) {
        const map = {button: 'button', a: 'link', input: 'textbox',
            select: 'combobox', textarea: 'textbox'};
        role = inputButton ? 'button' : (map[tag] || null);
        if (tag === 'a' && !actionable.getAttribute('href')) role = null;
    }
    const fieldLabel = """
    + _FIELD_LABEL_JS
    + r""";
    let name = actionable.getAttribute('aria-label');
    if (!name && inputButton) {
        name = (actionable.getAttribute(inputType === 'image' ? 'alt' : 'value') ||
            '').replace(/\s+/g, ' ').trim() || null;
    }
    if (!name && !inputButton) name = fieldLabel(actionable);
    if (!name) {
        const text = (actionable.textContent || '').replace(/\s+/g, ' ').trim();
        name = text ? text.slice(0, 120) : null;
    }
    if (!selector && !(role && name)) return null;
    return {selector: selector, role: role, name: name};
}"""
)


# The active modal dialog holding the element under a viewport point. Walks the
# hit-tested chain from the top document down through same-origin frames; the
# first dialog met is the outermost one, and hit testing already follows the
# stacking order, so a dialog painted over another wins. The box is the
# dialog's first element (from the dialog down toward the hit) that does not
# cover the viewport, so a Bootstrap ``.modal`` overlay yields its
# ``.modal-dialog``. Answers ``{status: "dialog", box}``, ``{status: "none"}``,
# or ``{status: "unknown"}`` when a frame on the chain is cross-origin or
# transformed and the chain cannot be followed.
_DIALOG_AT_JS = r"""([x, y]) => {
    // Modal dialogs only: a popover or date picker with role="dialog" leaves
    // the page behind live, and its rows stay identity evidence.
    const SELECTOR = 'dialog:modal, [aria-modal="true"], [role="alertdialog"], ' +
        '.modal.show';
    const visible = (el, win) => {
        const style = win.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden') return false;
        if (parseFloat(style.opacity) < 0.05) return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    let doc = document;
    let win = window;
    let ox = 0, oy = 0;
    let px = x, py = y;
    for (let depth = 0; depth < 9; depth++) {
        const hit = doc.elementFromPoint(px, py);
        if (!hit) return {status: 'none'};
        const dialog = hit.closest(SELECTOR);
        if (dialog && visible(dialog, win)) {
            const chain = [];
            for (let node = hit; node; node = node.parentElement) {
                chain.push(node);
                if (node === dialog) break;
            }
            const vw = win.innerWidth, vh = win.innerHeight;
            let box = null;
            for (let i = chain.length - 1; i >= 0; i--) {
                const r = chain[i].getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                if (r.width >= 0.95 * vw && r.height >= 0.95 * vh) continue;
                box = r;
                break;
            }
            if (!box) box = dialog.getBoundingClientRect();
            const left = Math.max(0, box.left), top = Math.max(0, box.top);
            const right = Math.min(vw, box.right), bottom = Math.min(vh, box.bottom);
            if (right <= left || bottom <= top) return {status: 'unknown'};
            return {status: 'dialog', box: [
                Math.floor(left + ox), Math.floor(top + oy),
                Math.ceil(right - left), Math.ceil(bottom - top),
            ]};
        }
        const tag = hit.localName;
        if (tag !== 'iframe' && tag !== 'frame') return {status: 'none'};
        let child;
        try { child = hit.contentDocument; } catch (_) { child = null; }
        if (!child || !hit.contentWindow) return {status: 'unknown'};
        const r = hit.getBoundingClientRect();
        if (!(hit.offsetWidth > 0 && hit.offsetHeight > 0)) return {status: 'unknown'};
        if (Math.abs(r.width / hit.offsetWidth - 1) > 0.01 ||
                Math.abs(r.height / hit.offsetHeight - 1) > 0.01) {
            return {status: 'unknown'};
        }
        const style = win.getComputedStyle(hit);
        const dx = r.left + hit.clientLeft + (parseFloat(style.paddingLeft) || 0);
        const dy = r.top + hit.clientTop + (parseFloat(style.paddingTop) || 0);
        ox += dx; oy += dy;
        px -= dx; py -= dy;
        doc = child;
        win = hit.contentWindow;
    }
    return {status: 'unknown'};
}"""


def _normalize_chord(key: str) -> str:
    """Normalize a key or chord like ``'Meta+a'`` to Playwright's format.

    Modifier aliases (``ctrl``, ``cmd``, ...) are canonicalized; common named
    keys are case-corrected; single characters pass through unchanged.

    Args:
        key: Key name or ``+``-joined chord (e.g. ``'Enter'``, ``'Meta+a'``).

    Returns:
        The Playwright-compatible key/chord string.
    """
    parts = [p for p in key.split("+") if p]
    normalized: list[str] = []
    for part in parts:
        lower = part.lower()
        if lower in _MODIFIER_ALIASES:
            normalized.append(_MODIFIER_ALIASES[lower])
        elif lower in _NAMED_KEYS:
            normalized.append(_NAMED_KEYS[lower])
        else:
            normalized.append(part)
    return "+".join(normalized)


#: The click guard (:meth:`PlaywrightBackend.structural_label_guard`),
#: installed by an init script at the start of every document, so its
#: capture-phase listeners on ``window`` run ahead of every page listener.
#: Dormant until armed for one click on one element; armed, it blocks the
#: press and the click whenever the element's label inputs changed since it
#: was armed (a MutationObserver, flushed with ``takeRecords`` in every
#: listener, and a fresh snapshot compared with the armed one: attributes,
#: text, and the computed ``::before``/``::after`` and own ``content``,
#: ``display`` and ``visibility`` of the element, its label nodes and their
#: first descendants, so a CSSOM relabel counts), or the input
#: is not on the element. A page that erases window listeners
#: (``document.open``) fails the guard's heartbeat. Formatted with the key.
#: The most nodes (the node itself included) the click guard observes in the
#: control and in each node that labels it. A larger label can't be observed
#: whole, so the guard refuses to arm and nothing is clicked.
LABEL_GUARD_MAX_NODES = 64

#: The click guard script's name in a stack trace (``//# sourceURL``), so a
#: test can tell the guard's own frames from page code.
CLICK_GUARD_SOURCE_URL = "oaflow-click-guard.js"

_CLICK_GUARD_JS = r"""
((key) => {
  if (Object.prototype.hasOwnProperty.call(window, key)) return;
  // Every read goes through a built-in captured here, before any page
  // script, and called with Reflect.apply: a getter or method the page
  // defines later (on a node, a prototype, Array or Object) never runs.
  // Lists are walked by index and results are built as strings, so a
  // patched iterator, push or toJSON can't change them either. Every
  // dictionary handed to a built-in (a property descriptor, observer
  // options) has a null prototype and only own data properties, and a list
  // a built-in iterates is a closed iterable, so converting them never
  // reads an inherited property the page may have defined. Entry points are
  // named oaflowClickGuard* so their frames can be told apart in a trace.
  const R = Reflect.apply;
  const defProp = Reflect.defineProperty;
  const getOwn = Object.getOwnPropertyDescriptor;
  const getter = (proto, name) => {
    const d = proto ? getOwn(proto, name) : undefined;
    return d && d.get ? d.get : null;
  };
  const getAttr = Element.prototype.getAttribute;
  const tagOf = getter(Element.prototype, 'tagName');
  const textOf = getter(Node.prototype, 'textContent');
  const connected = getter(Node.prototype, 'isConnected');
  const nameOf = getter(Node.prototype, 'nodeName');
  const parentOf = getter(Node.prototype, 'parentNode');
  const rootOf = Node.prototype.getRootNode;
  const qsa = Document.prototype.querySelectorAll;
  const elQsa = Element.prototype.querySelectorAll;
  const docById = Document.prototype.getElementById;
  const fragById = DocumentFragment.prototype.getElementById;
  const listLen = getter(NodeList.prototype, 'length');
  const listItem = NodeList.prototype.item;
  const recType = getter(MutationRecord.prototype, 'type');
  const recTarget = getter(MutationRecord.prototype, 'target');
  const recAdded = getter(MutationRecord.prototype, 'addedNodes');
  const recRemoved = getter(MutationRecord.prototype, 'removedNodes');
  const evType = getter(Event.prototype, 'type');
  const path = Event.prototype.composedPath;
  const prevent = Event.prototype.preventDefault;
  const stopNow = Event.prototype.stopImmediatePropagation;
  const MO = window.MutationObserver;
  const observe = MO.prototype.observe;
  const take = MO.prototype.takeRecords;
  const disconnect = MO.prototype.disconnect;
  const add = EventTarget.prototype.addEventListener;
  const dispatch = EventTarget.prototype.dispatchEvent;
  const Ev = window.Event;
  const stringify = JSON.stringify;
  const computed = window.getComputedStyle;
  const propOf = CSSStyleDeclaration.prototype.getPropertyValue;
  const freeze = Object.freeze;
  const ITER = Symbol.iterator;
  // A property descriptor with no prototype: ToPropertyDescriptor reads only
  // what is set here.
  const dataDesc = v => ({__proto__: null, value: v, writable: true,
    enumerable: true, configurable: true});
  // A list a built-in converts as a sequence, iterated without
  // Array.prototype: its own iterator, own next, and null-prototype results.
  const seq = arr => {
    const o = {__proto__: null};
    defProp(o, ITER, {__proto__: null, value: () => {
      let i = 0;
      return {__proto__: null, next: () => (i < arr.length
        ? {__proto__: null, done: false, value: arr[i++]}
        : {__proto__: null, done: true, value: undefined})};
    }});
    return o;
  };
  // Brand-checked getters: a built-in getter throws on the wrong kind of
  // object, so trying each one reads the element's own built-in value.
  const VALUE_TYPES = ['HTMLInputElement', 'HTMLTextAreaElement',
    'HTMLSelectElement', 'HTMLButtonElement', 'HTMLOptionElement',
    'HTMLOutputElement', 'HTMLDataElement', 'HTMLMeterElement',
    'HTMLProgressElement', 'HTMLLIElement'];
  const LABEL_TYPES = ['HTMLInputElement', 'HTMLTextAreaElement',
    'HTMLSelectElement', 'HTMLButtonElement', 'HTMLOutputElement',
    'HTMLMeterElement', 'HTMLProgressElement'];
  const collect = (types, name) => {
    const out = [];
    for (let i = 0; i < types.length; i += 1) {
      const ctor = window[types[i]];
      const g = ctor ? getter(ctor.prototype, name) : null;
      if (g) defProp(out, out.length, dataDesc(g));
    }
    return out;
  };
  const valueGetters = collect(VALUE_TYPES, 'value');
  const labelGetters = collect(LABEL_TYPES, 'labels');
  const branded = (getters, node) => {
    for (let i = 0; i < getters.length; i += 1) {
      let v;
      let ok = true;
      try { v = R(getters[i], node, []); } catch (err) { ok = false; }
      if (ok) return {__proto__: null, found: true, v};
    }
    return {__proto__: null, found: false, v: null};
  };
  const put = (list, v) => { defProp(list, list.length, dataDesc(v)); };
  const nodes = list => {
    const out = [];
    if (!list) return out;
    const n = R(listLen, list, []);
    for (let i = 0; i < n; i += 1) put(out, R(listItem, list, [i]));
    return out;
  };
  const isEl = n => {
    if (!n) return false;
    try { R(tagOf, n, []); return true; } catch (err) { return false; }
  };
  const enc = v => stringify(v === undefined ? null : v) + '\u0001';
  const attr = (el, a) => R(getAttr, el, [a]);
  const text = n => R(textOf, n, []);
  const words = s => {
    const out = [];
    let cur = '';
    const str = s === null ? '' : '' + s;
    for (let i = 0; i < str.length; i += 1) {
      const c = str[i];
      if (c === ' ' || c === '\t' || c === '\n' || c === '\r' || c === '\f') {
        if (cur) put(out, cur);
        cur = '';
      } else {
        cur += c;
      }
    }
    if (cur) put(out, cur);
    return out;
  };
  const byId = (root, id) => {
    try { return R(docById, root, [id]); } catch (err) { /* not a document */ }
    try { return R(fragById, root, [id]); } catch (err) { return null; }
  };
  const LOOK = ['content', 'display', 'visibility', 'content-visibility'];
  const PSEUDO = ['::before', '::after'];
  const MAX_LOOK = %(max_look)d;
  // How a node renders its label, for the node and every node under it:
  // generated ::before/::after text, its own computed content, and whether
  // it is shown. More than MAX_LOOK nodes (the node included) can't be
  // observed whole: the snapshot is then null.
  const look = node => {
    if (!isEl(node)) return '';
    const all = nodes(R(elQsa, node, ['*']));
    if (all.length + 1 > MAX_LOOK) return null;
    let out = enc(all.length + 1);
    for (let i = -1; i < all.length; i += 1) {
      const n = i < 0 ? node : all[i];
      const own = R(computed, window, [n]);
      for (let j = 0; j < LOOK.length; j += 1) out += enc(R(propOf, own, [LOOK[j]]));
      for (let k = 0; k < PSEUDO.length; k += 1) {
        const ps = R(computed, window, [n, PSEUDO[k]]);
        for (let j = 0; j < LOOK.length; j += 1) out += enc(R(propOf, ps, [LOOK[j]]));
      }
    }
    return out;
  };
  const ATTRS = ['role', 'aria-label', 'aria-labelledby', 'aria-describedby',
    'title', 'alt', 'value', 'hidden', 'aria-hidden', 'class', 'style', 'id',
    'type', 'disabled'];
  const EVENTS = ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click',
    'auxclick', 'dblclick', 'contextmenu', 'keydown', 'keypress', 'keyup',
    'touchstart', 'touchend'];
  const attrs = n => {
    let out = '';
    for (let i = 0; i < ATTRS.length; i += 1) out += enc(attr(n, ATTRS[i]));
    return out;
  };
  // The nodes that label the control: [id, node] pairs, then its labels.
  const refs = el => {
    const out = [];
    const root = R(rootOf, el, []);
    const kinds = ['aria-labelledby', 'aria-describedby'];
    for (let k = 0; k < kinds.length; k += 1) {
      const ids = words(attr(el, kinds[k]));
      for (let i = 0; i < ids.length; i += 1) put(out, [ids[i], byId(root, ids[i])]);
    }
    return out;
  };
  const labels = el => {
    const b = branded(labelGetters, el);
    return b.found ? nodes(b.v) : [];
  };
  // The whole evidence as one string, or null when it can't be read whole.
  // Throws on anything unreadable; callers treat a throw as null.
  const snapshot = el => {
    let out = enc(R(connected, el, [])) + enc(R(tagOf, el, [])) + attrs(el)
      + enc(text(el));
    const value = branded(valueGetters, el);
    out += enc(value.found) + enc(value.found ? '' + value.v : null);
    const own = look(el);
    if (own === null) return null;
    out += own;
    const rs = refs(el);
    for (let i = 0; i < rs.length; i += 1) {
      const n = rs[i][1];
      out += enc(rs[i][0]) + enc(n ? text(n) : null);
      if (n) {
        out += attrs(n);
        const seen = look(n);
        if (seen === null) return null;
        out += seen;
      }
    }
    const ls = labels(el);
    for (let i = 0; i < ls.length; i += 1) {
      out += enc(text(ls[i])) + enc(attr(ls[i], 'class')) + enc(attr(ls[i], 'style'));
      const seen = look(ls[i]);
      if (seen === null) return null;
      out += seen;
    }
    return out;
  };
  const styledNode = n => {
    const name = R(nameOf, n, []);
    return name === 'STYLE' || name === 'LINK';
  };
  const styled = records => {
    for (let i = 0; i < records.length; i += 1) {
      const r = records[i];
      const t = R(recTarget, r, []);
      if (R(recType, r, []) === 'characterData') {
        const p = R(parentOf, t, []);
        if (p && styledNode(p)) return true;
        continue;
      }
      if (t && styledNode(t)) return true;
      const moved = [R(recAdded, r, []), R(recRemoved, r, [])];
      for (let j = 0; j < 2; j += 1) {
        const ns = nodes(moved[j]);
        for (let k = 0; k < ns.length; k += 1) if (styledNode(ns[k])) return true;
      }
    }
    return false;
  };
  // A random event type no page code can know, for the heartbeat.
  const probe = 'oaflow' + Math.random() + Math.random();
  let beat = 0;
  let st = null;
  // Why the evidence no longer holds, or null. Throws when it can't tell.
  const changed = () => {
    if (st.tainted) return st.tainted;
    if (R(take, st.mo, []).length) st.tainted = 'the control or its label changed';
    else if (styled(R(take, st.docMo, []))) st.tainted = 'a stylesheet changed';
    else {
      const now = snapshot(st.el);
      if (now === null) st.tainted = 'the label grew too large to observe whole';
      else if (now !== st.snap) st.tainted = 'the control or its label changed';
    }
    return st.tainted;
  };
  const onControl = e => {
    const p = R(path, e, []);
    for (let i = 0; i < p.length; i += 1) if (p[i] === st.el) return true;
    return false;
  };
  const alive = () => {
    const before = beat;
    try { R(dispatch, window, [new Ev(probe)]); } catch (e) { return false; }
    return beat === before + 1;
  };
  const oaflowClickGuardBeat = () => { beat += 1; };
  R(add, window, [probe, oaflowClickGuardBeat, true]);
  const oaflowClickGuardListener = e => {
    if (!st) return;
    // Blocked unless the whole check finishes and passes: an exception
    // anywhere in it (a page getter, an unreadable node) blocks the input.
    let why = 'the label evidence could not be read';
    let type = '?';
    try {
      type = '' + R(evType, e, []);
      const c = changed();
      why = c ? c : (onControl(e) ? null : 'the input is not on the control');
    } catch (err) {
      why = 'the label evidence could not be read';
      st.tainted = st.tainted || why;
    } finally {
      // Block first: nothing recorded after the decision can undo it.
      if (why !== null) {
        R(prevent, e, []);
        R(stopNow, e, []);
      }
      try {
        put(st.events, type);
        if (why !== null) put(st.violations, type + ': ' + why);
      } catch (err) {
        st.tainted = st.tainted || 'the label evidence could not be read';
      }
    }
  };
  for (let i = 0; i < EVENTS.length; i += 1) {
    R(add, window, [EVENTS[i], oaflowClickGuardListener, true]);
  }
  const answer = (ok, reason) => (ok ? 'ok' : 'refused: ' + reason);
  const oaflowClickGuardArm = (tokenAttr, secret) => {
    if (st) {
      put(st.violations, 'armed twice');
      return answer(false, 'the guard is already armed');
    }
    if (!alive()) return answer(false, "the guard's listeners are not in this document");
    let mo = null;
    let docMo = null;
    try {
      const found = nodes(R(qsa, document, ['[' + tokenAttr + ']']));
      if (found.length !== 1) return answer(false, 'the control is not in this document');
      const el = found[0];
      const opts = {__proto__: null, attributes: true, characterData: true,
        childList: true, subtree: true};
      const oaflowClickGuardObserved = () => {
        if (st) st.tainted = 'the control or its label changed';
      };
      mo = new MO(oaflowClickGuardObserved);
      docMo = new MO(function oaflowClickGuardStyled(rs) {
        if (!st) return;
        try {
          if (styled(rs)) st.tainted = 'a stylesheet changed';
        } catch (err) {
          st.tainted = 'the label evidence could not be read';
        }
      });
      R(observe, mo, [el, opts]);
      const rs = refs(el);
      for (let i = 0; i < rs.length; i += 1) if (rs[i][1]) R(observe, mo, [rs[i][1], opts]);
      const ls = labels(el);
      for (let i = 0; i < ls.length; i += 1) R(observe, mo, [ls[i], opts]);
      R(observe, docMo, [document, {__proto__: null, characterData: true,
        childList: true, subtree: true, attributes: true,
        attributeFilter: seq(['href', 'media', 'disabled'])}]);
      const snap = snapshot(el);
      if (snap !== null) {
        st = {__proto__: null, el, secret, snap, tainted: null, violations: [],
          events: [], mo, docMo};
        return answer(true);
      }
    } catch (err) {
      /* refused below */
    }
    try { if (mo) R(disconnect, mo, []); if (docMo) R(disconnect, docMo, []); } catch (e2) { /* gone */ }
    return answer(false, 'the control or its label has more than ' + MAX_LOOK
      + " nodes in one part, or could not be read, so the whole label can't be observed");
  };
  const list = xs => {
    let out = '[';
    for (let i = 0; i < xs.length; i += 1) out += (i ? ',' : '') + stringify('' + xs[i]);
    return out + ']';
  };
  const oaflowClickGuardFinish = secret => {
    if (!st || st.secret !== secret) {
      return '{"ok":false,"violations":["the guard was not armed by this click"],"events":[]}';
    }
    // A change after the last input is the click's own effect (the dialog
    // closing); only an input judged after a change is a violation.
    const violations = st.violations;
    if (!alive()) put(violations, "the guard's listeners were removed during the click");
    const out = '{"ok":true,"violations":' + list(violations) + ',"events":' + list(st.events) + '}';
    try { R(disconnect, st.mo, []); R(disconnect, st.docMo, []); } catch (err) { /* gone */ }
    st = null;
    return out;
  };
  defProp(window, key, {
    __proto__: null,
    value: freeze({__proto__: null, arm: oaflowClickGuardArm,
      finish: oaflowClickGuardFinish}),
    enumerable: false, configurable: false, writable: false,
  });
})(%(key)s);
"""


class PlaywrightBackend:
    """`Backend` implementation over a Playwright sync-API `Page`.

    Attributes:
        page: The underlying Playwright page (public so record-time helpers
            such as the demo driver may use locators; replay never does).
    """

    # Guarded keyboard actuation normally requires the focused element to sit
    # in a record row. A backend for a new-record form (no row exists yet) may
    # opt in to admitting a focused, uniquely identified form control instead;
    # identity readback against the compiled template still decides.
    keyboard_admits_form_fields: bool = False

    #: See ``__init__``; class default for instances built without it.
    native_fill = False

    def __init__(
        self,
        page: "Page",
        *,
        screenshot_scale: Literal["css", "device"] = "device",
        screenshot_mask_selectors: tuple[str, ...] = (),
        structural_state_reader: Optional[Callable[[], dict[str, Any]]] = None,
        screenshot_guard: Optional[Callable[[], None]] = None,
        closed_page_frame: bool = False,
        bring_to_front_before_capture: bool = False,
        native_fill: Optional[bool] = None,
        ws_guard: Optional[str] = None,
    ) -> None:
        """Wrap an existing Playwright page.

        Args:
            page: A Playwright page.
            ws_guard: What :func:`prepare_ws_guard` returned for the page's
                context (kept for callers; the backend looks the guard up on
                the context, or prepares it). Documents opened before it was
                prepared can't hold a create-form save.
            native_fill: Insert typed text in one call when the focused
                element is an ordinary text field. Off by default; the
                ``fast`` speed profile (``runtime/speed.py``) turns it on
                through ``OPENADAPT_FLOW_NATIVE_FILL=1``. Custom widgets always
                get key-by-key typing.
            screenshot_scale: Pixel scale for retained screenshots. The
                ordinary launched-browser path uses Playwright's ``device``
                default. A browser attached through CDP uses ``css`` so DOM
                event coordinates and retained frame pixels stay in the same
                coordinate system even on a high-density display.
            screenshot_mask_selectors: CSS selectors whose matching elements
                are blacked out by Chromium before screenshot bytes reach
                Python. The interactive recorder uses this for password and
                declared-secret fields on every retained frame. Locators are
                rebuilt from every current document frame for each screenshot
                so a child-frame field or a frame added after startup cannot
                bypass the mask.
            structural_state_reader: Optional source-time sanitized URL/title
                reader. Recording paths use it to keep raw reflected secrets
                out of Python-side structural evidence.
            screenshot_guard: Optional fail-closed check that runs before
                Chromium creates screenshot bytes. Recording paths use it to
                bind or refuse closed-shadow secret boundaries.
            closed_page_frame: Multi-surface PAGE surfaces only (a popup or
                tab, docs/MULTI_SURFACE.md). Once the page has closed itself,
                ``screenshot`` returns an all-black frame of the last size
                instead of raising: a closed popup shows nothing. It never
                shows another window, every screen postcondition fails on it,
                and acting elsewhere still needs an explicit surface switch.
                The primary page keeps the default (a closed page raises).
            bring_to_front_before_capture: Make ``page`` the browser's
                foreground tab before each screenshot. Chromium draws no new
                frames for a background tab, so a capture of one can wait
                forever (Playwright's own launch disables that throttling with
                command-line flags; a person's browser reached over CDP has no
                such flags). Recording in an attached browser sets this: a
                popup or tab the recorded page opens takes the foreground, and
                the opener's after-frame must still be a live, current frame.
        """
        if native_fill is None:
            native_fill = os.environ.get("OPENADAPT_FLOW_NATIVE_FILL", "0") != "0"
        self.native_fill = bool(native_fill)
        self.page = page
        self._closed_page_frame = closed_page_frame
        self._bring_to_front_before_capture = bring_to_front_before_capture
        self._last_frame_size: Optional[tuple[int, int]] = None
        # JavaScript dialogs (docs/MULTI_SURFACE.md, "Dialogs"): no listener
        # is registered until a step arms one, so a bundle without dialog
        # steps keeps Playwright's default (dismiss) exactly as before.
        self._dialog_listening = False
        self._dialog_armed: Optional[
            tuple[str, Optional[str], Optional[re.Pattern[str]], Optional[str], int]
        ] = None
        self._dialogs_seen: list[dict[str, Any]] = []
        self._dialog_document_generation = 0
        self._choice: Any = None
        self._screenshot_scale = screenshot_scale
        self._screenshot_mask_selectors = screenshot_mask_selectors
        self._structural_state_reader = structural_state_reader
        self._screenshot_guard = screenshot_guard
        self._screenshot_frame_generation = 0
        self._screenshot_frame_listener = self._handle_screenshot_frame_lifecycle
        self._screenshot_frame_tracking = False
        if self._screenshot_mask_selectors:
            for event in ("frameattached", "framedetached", "framenavigated"):
                self.page.on(event, self._screenshot_frame_listener)
            self._screenshot_frame_tracking = True
        # Opaque per-backend key keeps the WeakMap private from ordinary page
        # code. Python retains only token material keyed by the public
        # SHA-256 fingerprint; target/row text stays page-local and ephemeral.
        self._structural_store_key = f"__oaflow_structural_{uuid.uuid4().hex}"
        # Fields this backend typed into, kept page-side per document (element
        # references only) for submit bindings. A new backend starts empty.
        self._fill_store_key = f"__oaflow_filled_{uuid.uuid4().hex}"
        self._fill_value_slot = f"__oaflow_filled_values_{uuid.uuid4().hex}"
        self._form_wire: Any = None
        # The page-side guard (see _arm_wire_check): one per browser context,
        # kept in each document under a private key, installed by an init
        # script so documents loaded from now on are guarded from their
        # start. A page opened before it (``launch`` and the CLI prepare
        # theirs first) can't hold a save.
        (
            self._ws_guard_key,
            self._ws_guard_proof,
            self._ws_guard_late,
        ) = _ws_guard_secrets(self.page)
        # The current hold's id and the secret that ends it (its hash goes
        # to the page with the hold; the secret only when the hold ends).
        self._ws_hold: Optional[str] = None
        self._ws_release = ""
        self._ws_commitment = ""
        self._ws_hold_script: Any = None
        self._held_pages: list[tuple[Any, Callable[[Any], None]]] = []
        try:
            # A message that still reaches the wire from this page's
            # WebSockets while a save is held is reported.
            self.page.on("websocket", self._watch_websocket)
        except Exception:  # noqa: BLE001 - a page stand-in without events
            pass
        self._structural_tokens: dict[str, _StructuralGuard] = {}
        self._native_select_captures: dict[str, _NativeSelectBinding] = {}
        self._native_selected_proof: Optional[_NativeSelectBinding] = None
        self._guarded_coordinate: Optional[_CoordinateGuard] = None
        # One-shot expectation that the next click closes this page surface
        # (Step.closes_surface; see expect_page_close).
        self._page_close_expected = False
        self._guarded_keyboard: Optional[_KeyboardGuard] = None
        self._qualification_environment: Optional[tuple[str, str, str, str]] = None
        self._qualification_input_guard: Optional[Callable[[], None]] = None
        self._presentation_viewport_loaded = False
        self._presentation_viewport: Optional[tuple[int, int, float]] = None
        # DOM + network quiescence signal for the browser settle (see
        # openadapt_flow.backends._page_quiescence). Armed at construction:
        # network requests issued before this point are not tracked.
        self._quiescence = PageQuiescence(page)
        # The server's answers to write requests, kept as save evidence (see
        # openadapt_flow.backends._server_responses). Never a check.
        self._server_responses = ServerResponseLog(page)

    def server_response_mark(self) -> int:
        """Where the log of server answers to write requests stands now."""
        return self._server_responses.mark()

    def server_responses_since(self, mark: int) -> list[Any]:
        """Server answers to the page's own write requests sent after
        ``mark``; never blocks on a response body."""
        return self._server_responses.since(mark)

    @property
    def viewport(self) -> tuple[int, int]:
        """(width, height) of the page viewport in pixels."""
        size = self.page.viewport_size
        if size is None:
            # A Chromium page reached through ``connect_over_cdp`` normally
            # has no Playwright viewport emulation. Reading the live CSS
            # viewport avoids both the old fixed 1280x800 fallback and any
            # mutation of the operator's browser window.
            try:
                live = self.page.evaluate(
                    "() => ({width: window.innerWidth, height: window.innerHeight})"
                )
                width = int(live["width"])
                height = int(live["height"])
                if width > 0 and height > 0:
                    return (width, height)
            except Exception:
                pass
            return VIEWPORT
        return (size["width"], size["height"])

    def browser_presentation_viewport(self) -> Optional[tuple[int, int, float]]:
        """Return exact top-level CSS geometry for an external overlay.

        This is presentation metadata only.  It neither injects into the page
        nor exposes a selector or target identity, and replay never consumes it
        for resolution, actuation, or verification.
        """

        size = self.page.viewport_size
        if size is None:
            return None
        dimensions = (int(size["width"]), int(size["height"]))
        if self._presentation_viewport_loaded:
            cached = self._presentation_viewport
            if cached is None or cached[:2] != dimensions:
                return None
            return cached
        self._presentation_viewport_loaded = True
        try:
            dpr = float(self.page.evaluate("() => window.devicePixelRatio"))
            if not math.isfinite(dpr) or dpr <= 0:
                return None
            self._presentation_viewport = (*dimensions, dpr)
        except Exception:
            self._presentation_viewport = None
        return self._presentation_viewport

    # -- structural observations (openadapt_flow.backend.StructuralBackend) --

    @property
    def url(self) -> Optional[str]:
        """Current page URL, or None if momentarily unobservable."""
        if self._structural_state_reader is not None:
            try:
                value = self._structural_state_reader().get("url")
                return value if isinstance(value, str) else None
            except Exception:
                return None
        try:
            return self.page.url
        except Exception:
            return None

    @property
    def page_title(self) -> Optional[str]:
        """Current page title, or None if momentarily unobservable."""
        if self._structural_state_reader is not None:
            try:
                value = self._structural_state_reader().get("title")
                return value if isinstance(value, str) else None
            except Exception:
                return None
        try:
            return self.page.title()
        except Exception:
            return None

    @property
    def page_count(self) -> Optional[int]:
        """Open pages in the browser context (new tabs are visible here even
        though the single-page screenshot never shows them)."""
        try:
            return sum(1 for page in self.page.context.pages if not page.is_closed())
        except Exception:
            return None

    def wait_for_page_count_above(self, count: int, timeout_s: float) -> bool:
        """Wait on the context's ``page`` event until more than ``count``
        pages are open, or ``timeout_s`` passes. True when they are.

        Event-driven on purpose: with the sync API a sleep dispatches
        nothing, so a popup a click opened can stay out of
        ``context.pages`` until the next Playwright call.
        """

        import time as _time

        deadline = _time.monotonic() + max(0.0, float(timeout_s))
        while True:
            current = self.page_count
            if current is not None and current > count:
                return True
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                return False
            try:
                self.page.context.wait_for_event(
                    "page", timeout=max(1.0, remaining * 1000.0)
                )
            except Exception:
                # Timed out (or the context closed): one last look above.
                current = self.page_count
                return current is not None and current > count

    # -- live execution-context identity -------------------------------

    def _bind_context_identity(self, kind: str, value: str) -> bool:
        """Bind one observed context value to every pending one-shot guard."""

        pending = bool(
            self._structural_tokens
            or self._guarded_coordinate is not None
            or self._guarded_keyboard is not None
        )
        if not pending:
            return True
        try:
            root_valid = bool(
                self.page.evaluate(
                    _BIND_CONTEXT_IDENTITY_JS,
                    {
                        "storeKey": self._structural_store_key,
                        "kind": kind,
                        "value": value,
                    },
                )
            )
        except Exception:
            return False
        if not root_valid:
            return False
        # A child frame has its own Window and guard store, while application,
        # session, and workflow-state identity are deliberately top-level
        # contracts. Retain only those bounded values in Python and compare
        # them again immediately before delivery. The target descriptor and
        # row identity remain exclusively inside the child frame.
        guards: list[_StructuralGuard | _CoordinateGuard | _KeyboardGuard] = list(
            self._structural_tokens.values()
        )
        if self._guarded_coordinate is not None:
            guards.append(self._guarded_coordinate)
        if self._guarded_keyboard is not None:
            guards.append(self._guarded_keyboard)
        for guard in guards:
            guard.context[kind] = value
        return True

    @staticmethod
    def _origin_from_url(current_url: object) -> Optional[str]:
        """Normalize one observed browser URL to its exact origin."""

        try:
            if not isinstance(current_url, str):
                return None
            parts = urlsplit(current_url)
            scheme = parts.scheme.lower()
            hostname = parts.hostname
            port = parts.port
        except (AttributeError, TypeError, ValueError):
            return None
        except Exception:
            return None

        if scheme not in {"http", "https"} or not hostname:
            return None
        hostname = hostname.lower().rstrip(".")
        if not hostname or len(hostname) > 253:
            return None
        rendered_host = f"[{hostname}]" if ":" in hostname else hostname
        origin = f"{scheme}://{rendered_host}"
        if port is not None and not (
            (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
        ):
            origin += f":{port}"
        if len(origin) > 320:
            return None
        return origin

    def _application_identity_value(self) -> Optional[str]:
        """Observe the top-level origin without mutating any pending guard."""

        try:
            current_url = self.page.url
        except Exception:
            return None
        return self._origin_from_url(current_url)

    def _qualification_environment_values(
        self,
    ) -> Optional[tuple[str, str, str, str]]:
        """Read origin, version, and session in one top-level JS observation."""

        try:
            payload = self.page.evaluate(
                """() => ({
                    href: window.location.href,
                    versions: Array.from(document.head.querySelectorAll(
                        'meta[name="openadapt-application-version"]'
                    ), node => node.getAttribute('content')),
                    sessions: Array.from(document.head.querySelectorAll(
                        'meta[name="openadapt-session-identity"]'
                    ), node => node.getAttribute('content')),
                    environments: Array.from(document.head.querySelectorAll(
                        'meta[name="openadapt-environment-identity"]'
                    ), node => node.getAttribute('content')),
                })"""
            )
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        origin = self._origin_from_url(payload.get("href"))
        versions = payload.get("versions")
        sessions = payload.get("sessions")
        environments = payload.get("environments")
        if (
            origin is None
            or not isinstance(versions, list)
            or len(versions) != 1
            or not isinstance(versions[0], str)
            or _APPLICATION_VERSION_PATTERN.fullmatch(versions[0]) is None
            or not isinstance(sessions, list)
            or len(sessions) != 1
            or not isinstance(sessions[0], str)
            or _SESSION_IDENTITY_PATTERN.fullmatch(sessions[0]) is None
            or not isinstance(environments, list)
            or len(environments) != 1
            or not isinstance(environments[0], str)
            or _SESSION_IDENTITY_PATTERN.fullmatch(environments[0]) is None
        ):
            return None
        return origin, versions[0], sessions[0], environments[0]

    def qualification_environment_identity(
        self,
    ) -> Optional[tuple[str, str, str, str]]:
        """Bind one atomic environment observation for qualification replay."""

        observed = self._qualification_environment_values()
        if observed is None:
            return None
        self._qualification_environment = observed
        return observed

    def _assert_qualification_environment_current(self) -> None:
        """Refuse every input edge after a bound qualification context changes."""

        if self._qualification_input_guard is not None:
            self._qualification_input_guard()
        expected = self._qualification_environment
        if (
            expected is not None
            and self._qualification_environment_values() != expected
        ):
            raise StructuralResolutionRefused(
                "qualification browser environment changed before input"
            )

    def set_qualification_input_guard(
        self, guard: Optional[Callable[[], None]]
    ) -> None:
        """Install or clear the run-scoped qualification input guard."""

        self._qualification_input_guard = guard

    def application_identity(self) -> Optional[str]:
        """Return and bind the live top-level browser origin.

        User information, path, query, and fragment are never included, so
        record identifiers and other sensitive navigation state cannot enter
        identity evidence. Default ports are omitted.
        """

        origin = self._application_identity_value()
        if origin is None:
            return None
        return origin if self._bind_context_identity("application", origin) else None

    def application_version_identity(self) -> Optional[str]:
        """Return an exact, application-owned version marker from ``<head>``."""

        value = self._context_meta_content(_APPLICATION_VERSION_META)
        observed = (
            value
            if value is not None and _APPLICATION_VERSION_PATTERN.fullmatch(value)
            else None
        )
        if observed is None:
            return None
        return (
            observed
            if self._bind_context_identity("application_version", observed)
            else None
        )

    def _context_meta_content(self, name: str) -> Optional[str]:
        """Read one unambiguous live ``<head>`` context marker."""

        try:
            locator = self.page.locator(f'head > meta[name="{name}"]')
            if locator.count() != 1:
                return None
            content = locator.get_attribute("content")
        except Exception:
            return None
        return content if isinstance(content, str) else None

    def session_identity(self) -> Optional[str]:
        """Return the live opaque session digest declared by the page.

        The contract is exactly one direct ``<head>`` meta named
        ``openadapt-session-identity`` with a 64-character lowercase
        hexadecimal ``content`` value. Missing, duplicate, malformed, or
        unreadable markers return ``None``.
        """

        value = self._context_meta_content(_SESSION_IDENTITY_META)
        observed = (
            value
            if value is not None and _SESSION_IDENTITY_PATTERN.fullmatch(value)
            else None
        )
        if observed is None:
            return None
        return observed if self._bind_context_identity("session", observed) else None

    def workflow_state_identity(self) -> Optional[str]:
        """Return the live, application-declared PHI-free workflow-state token.

        The contract is exactly one direct ``<head>`` meta named
        ``openadapt-workflow-state``. Its ``content`` must be a 1-128 character
        lowercase machine token containing only letters, digits, ``.``, ``_``,
        ``:``, and ``-``. Missing, duplicate, malformed, or unreadable markers
        return ``None``.
        """

        value = self._context_meta_content(_WORKFLOW_STATE_IDENTITY_META)
        observed = (
            value
            if value is not None and _WORKFLOW_STATE_IDENTITY_PATTERN.fullmatch(value)
            else None
        )
        if observed is None:
            return None
        return (
            observed
            if self._bind_context_identity("workflow_state", observed)
            else None
        )

    def _context_guard_is_current(
        self,
        guard: _StructuralGuard | _CoordinateGuard | _KeyboardGuard,
    ) -> bool:
        """Re-read every bound top-level identity immediately before input."""

        if self._qualification_environment is not None and (
            self._qualification_environment_values() != self._qualification_environment
        ):
            return False
        for kind, expected in guard.context.items():
            if kind == "application":
                observed = self._application_identity_value()
            elif kind == "session":
                value = self._context_meta_content(_SESSION_IDENTITY_META)
                observed = (
                    value
                    if value is not None and _SESSION_IDENTITY_PATTERN.fullmatch(value)
                    else None
                )
            elif kind == "application_version":
                value = self._context_meta_content(_APPLICATION_VERSION_META)
                observed = (
                    value
                    if value is not None
                    and _APPLICATION_VERSION_PATTERN.fullmatch(value)
                    else None
                )
            elif kind == "workflow_state":
                value = self._context_meta_content(_WORKFLOW_STATE_IDENTITY_META)
                observed = (
                    value
                    if value is not None
                    and _WORKFLOW_STATE_IDENTITY_PATTERN.fullmatch(value)
                    else None
                )
            else:  # defensive: a new unreviewed identity kind cannot pass
                return False
            if observed != expected:
                return False
        return True

    # -- structured-text identity (openadapt_flow.backend.IdentityBackend) --

    def structured_text_at(self, x: int, y: int) -> Optional[str]:
        """Return the DOM text of the element/row under viewport pixel (x, y).

        Identity in this stack is verified against STRUCTURED text where the
        backend can provide it (see :class:`IdentityBackend`): the browser
        hands back the REAL characters of the row under the point -- a genuine
        digit ``0`` vs a letter ``O`` -- so the same-name/same-DOB
        glyph-collapse that defeats OCR (``MG4408`` vs ``MG44O8`` reading
        identically) simply cannot occur here; the two rows are different
        strings in the DOM.

        The point is in the same coordinate space as :meth:`click` (viewport
        CSS pixels at deviceScaleFactor=1). ``document.elementFromPoint`` finds
        the node under the point; we require an enclosing ROW-LIKE container
        (``tr`` / ``[role=row]`` / ``li`` / ``[role=listitem]``) so identity is
        judged on the whole record row (MRN + name + DOB + ...), not a single
        cell. An explicit ``data-openadapt-identity`` or accessible row name is
        authoritative; otherwise the row text EXCLUDING the clicked target's
        own cell/subtree is used -- that cell's label is
        the mutable evidence the ladder heals through (an Open->View relabel of
        the clicked control must not change identity), mirroring the OCR band
        excluding the target's own crop; identity rests on the row's OTHER
        cells (MRN, name, DOB, ...). A point with NO row-like ancestor -- a
        standalone control whose own text is a mutable, healable label --
        returns None (identity for such controls stays on the OCR / heal path).
        The one exception is a data-entry FORM FIELD (input / select /
        textarea, never a button) inside a small labeled group: its identity
        is the group's label text plus the current values of the group's
        OTHER controls, excluding the field itself (see
        ``_FIELD_GROUP_IDENTITY_JS``) -- the DOM counterpart of the OCR band
        read across the field's row.
        Whitespace is collapsed. Returns None when nothing is under the point
        or on any evaluation failure (never raises) -- the identity ladder then
        falls back to the OCR tier.
        """
        try:
            point = self._frame_point(int(x), int(y))
            if point is None:
                return None
            result = point.scope.evaluate(
                _STRUCTURED_TEXT_AT_JS,
                [point.x, point.y],
            )
        except Exception:
            return None
        return result or None

    def dialog_region_at(
        self, x: int, y: int
    ) -> tuple[str, Optional[tuple[int, int, int, int]]]:
        """The box of the active dialog holding viewport pixel (x, y).

        Returns ``("dialog", (x, y, w, h))`` when the element under the point
        sits in an open modal dialog (a modal ``dialog``, ``aria-modal``, an
        ``alertdialog``, or a shown Bootstrap modal), the outermost one along the frame
        chain; ``("none", None)`` when the chain was followed and no dialog
        holds the point; ``("unknown", None)`` when it could not be followed
        (a cross-origin or transformed frame, an evaluation error). Callers
        that need a dialog treat ``unknown`` as a failed check. Never raises.
        """
        try:
            result = self.page.evaluate(_DIALOG_AT_JS, [int(x), int(y)])
        except Exception:
            return ("unknown", None)
        if not isinstance(result, dict):
            return ("unknown", None)
        status = result.get("status")
        if status == "none":
            return ("none", None)
        box = result.get("box")
        if (
            status == "dialog"
            and isinstance(box, list)
            and len(box) == 4
            and all(isinstance(v, (int, float)) for v in box)
            and box[2] > 0
            and box[3] > 0
        ):
            bx, by, bw, bh = (int(v) for v in box)
            if not (bx <= int(x) < bx + bw and by <= int(y) < by + bh):
                return ("unknown", None)
            return ("dialog", (bx, by, bw, bh))
        return ("unknown", None)

    def identity_candidates_at(self, x: int, y: int) -> Optional[dict[str, Any]]:
        """Census of the rows that show the same record identity as (x, y).

        ``structured_text_at`` says what the row under the point is; this says
        whether any OTHER shown row says the same thing. Two worklist rows
        reading "John Smith Follow-up Dr Lee" are both a verified match for
        the recorded text, so the text alone cannot pick the recorded record
        (see :class:`openadapt_flow.backend.IdentityCandidatesBackend`).

        Returns ``{"record_key", "incomplete", "candidates"}``: the stable
        record id of the row under the point (app-owned ``data-*`` ids and the
        row link's path, or None), whether the document had too many rows to
        scan, and one entry per shown row with the same identity (the row
        under the point included, ``self`` true) carrying its record id and
        its offset ``(dx, dy)`` from the row under the point, in viewport CSS
        pixels. ``{"row": False}`` when the point has no row identity (a
        standalone control, a form field); None when the census failed.
        """
        try:
            point = self._frame_point(int(x), int(y))
            if point is None:
                return None
            result = point.scope.evaluate(
                _IDENTITY_CANDIDATES_AT_JS,
                [point.x, point.y, IDENTITY_CANDIDATE_ROW_CAP],
            )
        except Exception:
            return None
        if not isinstance(result, dict):
            return None
        # Offsets are in the hit frame's own pixels. Outside the top-level
        # document they cannot be mapped back with certainty, so a retarget
        # is not offered there; the count still holds.
        result["top_level"] = not point.frame_path
        return result

    def text_value_at(self, x: int, y: int) -> Optional[str]:
        """Return the exact value of the editable control under ``(x, y)``.

        This is an optional structural observation used only to verify that a
        TYPE action landed. It never appears in a report or event log. A point
        over a non-editable control, an inaccessible custom widget, or an
        evaluation error returns ``None`` so the runtime falls back to its
        visual verifier.
        """
        try:
            point = self._frame_point(int(x), int(y))
            if point is None:
                return None
            result = point.scope.evaluate(_TEXT_VALUE_AT_JS, [point.x, point.y])
        except Exception:
            return None
        return result if isinstance(result, str) else None

    def displayed_text_at(self, x: int, y: int) -> Optional[str]:
        """Return the text the element under ``(x, y)`` shows, from the DOM.

        A read-only structural observation for a demonstrated read-back. Never
        logged. Returns None when the point hits nothing or evaluation fails.
        """
        try:
            point = self._frame_point(int(x), int(y))
            if point is None:
                return None
            result = point.scope.evaluate(_DISPLAYED_TEXT_AT_JS, [point.x, point.y])
        except Exception:
            return None
        return result if isinstance(result, str) else None

    def focused_text_value(self) -> Optional[str]:
        """Return the exact value of the currently focused editable control."""

        return self._focused_element_eval(_EDITABLE_VALUE_JS)

    def focused_element_matches(self, selector: str) -> Optional[bool]:
        """Whether the focused element (through frames) matches ``selector``.

        None when it can't be read. Used by the ``local_edit`` postcondition.
        """

        result = self._focused_element_call(
            "(el, sel) => { try { return el.matches(sel); } catch (e) { return null; } }",
            arg=selector,
            with_arg=True,
        )
        return result if isinstance(result, bool) else None

    def focus_identity(self) -> Optional[dict[str, Any]]:
        """Who has the focus: its testid, id, role and name, and how many share them.

        For the ``focus_on`` postcondition. ``testid_count`` / ``id_count``
        count the elements with the same ``data-testid`` / ``id`` in the
        focused element's document; ``role_name_count`` counts the elements
        with the same role and accessible name on the page (Playwright's own
        accessibility tree, as replay resolves a role and a name). Role and
        name are read only in the top document. ``active_option`` is whether
        an option of the focused control is active: its
        ``aria-activedescendant`` names an element, or the listbox it
        controls has an ``aria-selected`` option. ``{"none": True}`` when
        nothing has the focus; None when it can't be read.
        """

        frame_path: list[str] = []
        info = self._focused_element_call(_FOCUS_IDENTITY_JS, frame_path_out=frame_path)
        if not isinstance(info, dict) or info.get("unreadable"):
            return None
        if info.get("none"):
            return {"none": True}
        role: Optional[str] = None
        name: Optional[str] = None
        role_name_count = 0
        if info.get("top"):
            try:
                snapshot = self.page.locator(":focus").aria_snapshot(timeout=1000)
            except Exception:  # noqa: BLE001 - no snapshot: no role and name
                snapshot = ""
            first = snapshot.splitlines()[0] if snapshot else ""
            match = _ARIA_LINE.match(first)
            if match:
                role = match.group(1)
                name = (match.group(2) or "").replace('\\"', '"').strip() or None
            if role and name:
                try:
                    role_name_count = self.page.get_by_role(
                        role,  # type: ignore[arg-type]
                        name=name,
                        exact=True,
                    ).count()
                except Exception:  # noqa: BLE001 - uncountable is not unique
                    role_name_count = 0
        return {
            "none": False,
            "tag": info.get("tag"),
            "testid": info.get("testid"),
            "testid_count": int(info.get("testid_count") or 0),
            "id": info.get("id"),
            "id_count": int(info.get("id_count") or 0),
            "role": role,
            "name": name,
            "role_name_count": role_name_count,
            "active_option": info.get("active_option") is True,
            "frame_path": list(frame_path),
        }

    def element_texts(
        self, selector: str, frame_path: tuple[str, ...] = ()
    ) -> Optional[list[str]]:
        """The rendered text of every element matching ``selector``.

        Read in the frame ``frame_path`` names (outermost first). ``None``
        when the frame is missing or ambiguous, or the read fails; an empty
        list means the frame is there and nothing matches. Read-only; never
        raises.
        """

        try:
            scope = self._resolve_scope(tuple(frame_path))
            if scope is None:
                return None
            texts = scope.locator(selector).all_inner_texts()
        except Exception:  # noqa: BLE001 - unreadable is None
            return None
        return [str(text) for text in texts]

    def focused_select_label(self) -> Optional[str]:
        """The focused ``<select>``'s selected option label, or None."""

        return self._focused_element_eval(
            "(el) => { if (!el || el.tagName !== 'SELECT') return null; "
            "const opt = el.selectedOptions && el.selectedOptions[0]; "
            "return opt ? (opt.label || opt.textContent || '') : null; }"
        )

    def focused_field_label(self) -> Optional[str]:
        """Return the focused field's best available human label, or None.

        RECORD-TIME seam (:class:`openadapt_flow.backend.FieldLabelBackend`):
        when the demonstrator types, the recorder captures the receiving
        field's label -- associated DOM ``<label>``, ``aria-label`` /
        ``aria-labelledby``, ``placeholder``, ``name`` attribute, or ``title``,
        best-first -- as passive evidence for the compile-time
        parameter-proposal pass. A cheap read-only DOM query on the focused
        element (same frame-descent discipline as :meth:`focused_text_value`);
        never called at replay, never raises.
        """

        return self._focused_element_eval(_FIELD_LABEL_JS)

    def focused_field_credential(self) -> Optional[dict[str, Any]]:
        """Whether the focused field takes a sign-in credential, and where it is.

        RECORD-TIME seam (:class:`openadapt_flow.backend.CredentialFieldBackend`).
        Returns ``{"kind": "password" | "new-password" | "username" |
        "one-time-code" | "unknown", "box": (x, y, w, h)}``
        or None. The rules use only the page's own markup, the way a browser's
        password manager finds a sign-in form:

        * ``password``: an ``<input type="password">``, or an input whose
          ``autocomplete`` names ``current-password`` (``new-password`` when
          it names that: a password change or sign-up);
        * ``username``: an input whose ``autocomplete`` names ``username``,
          or the uniquely paired text, email or phone input across all
          password candidates in the composed form (the document when it has
          no form). Ambiguous controls return ``unknown``; CSS visibility is
          not used as evidence that a password candidate is irrelevant;
          ``one-time-code``: ``autocomplete`` names it (a second factor).

        ``box`` is in top-document viewport pixels, or None when the
        element's box could not be read. Read-only and never raises. None
        means the control was read and takes no credential; ``unknown``
        means it could not be read (any doubt about the frame chain, see
        :meth:`_focused_element_call`), and the recorder then refuses to type
        a declared input into it.
        """

        box: dict[str, float] = {}
        kind = self._focused_element_call(_FIELD_CREDENTIAL_JS, box_out=box)
        if kind == "none":
            return None
        if kind not in _CREDENTIAL_KINDS:
            # The focused control could not be read (a frame chain that does
            # not verify, a failed call). The recorder refuses to type a
            # declared input into it.
            return {"kind": "unknown", "box": None}
        try:
            rect: Optional[tuple[int, int, int, int]] = (
                int(box["x"]),
                int(box["y"]),
                max(1, int(round(box["width"]))),
                max(1, int(round(box["height"]))),
            )
        except (KeyError, TypeError, ValueError):
            rect = None
        return {"kind": kind, "box": rect}

    def credential_field_at(self, x: int, y: int) -> Optional[str]:
        """The credential kind of the field at a top-document point, or None.

        ``"frame"`` when the point is inside a frame (not looked into), and
        ``"unknown"`` when the page can't be read: the recorder then keeps a
        sign-in field blacked out, the safe direction.
        """

        try:
            found = self.page.evaluate(_CREDENTIAL_AT_JS, [int(x), int(y)])
        except Exception:
            return "unknown"
        return found if found in (*_CREDENTIAL_KINDS, "frame", "unknown") else None

    def _focused_element_eval(self, js: str) -> Optional[str]:
        """Evaluate ``js`` on the focused element, descending nested frames.

        The focused element is bound in its EXACT document/frame context: at
        each iframe/frame boundary the descent re-proves the frame chain
        (selector uniqueness, identity, geometry) before entering, mirroring
        :meth:`_frame_point`'s fail-closed posture. Returns the string result
        or None on any mismatch/failure (never raises).
        """

        result = self._focused_element_call(js)
        return result if isinstance(result, str) else None

    def _register_focused_field(self) -> None:
        """Remember the focused field as one this backend is typing into.

        Submit bindings relate an unlabeled control to the fields the program
        filled (:mod:`openadapt_flow.submit_binding`). A failure here is not
        an error: a field that was not registered makes a later binding check
        refuse, which is the safe direction.
        """

        self._focused_element_call(
            _REGISTER_FILLED_FIELD_JS, arg=self._fill_store_key, with_arg=True
        )

    def _snapshot_focused_field(self, typed: str) -> None:
        """Remember what the focused field holds now that ``typed`` is in,
        and whether that is exactly ``typed``.

        A create-new form's identity check compares each filled field with
        this snapshot before the save. A field with no snapshot, or one that
        did not end up holding exactly what was typed, counts as changed, so
        a failure here makes that check refuse: the safe direction.
        """

        self._focused_element_call(
            _SNAPSHOT_FILLED_VALUE_JS,
            arg={"key": self._fill_value_slot, "typed": typed},
            with_arg=True,
        )

    def form_identity_at(self, x: int, y: int, identity: FormIdentity) -> Optional[str]:
        """Check a create-new form's identity for the control at a point.

        Returns None when the control is still the submit button of the
        demonstrated form (same address, method and set of fields), the form
        owns exactly the fields this run typed into, each holding exactly what
        the run typed, and every other field holds its demonstrated value.
        Then it arms a one-shot guard that cancels any other submit during the
        click (:meth:`form_submit_guard_refusal` reports it). Otherwise the
        reason, in plain words, including when the page can't be read.
        """

        late = self.cancel_form_submit_guard()
        if late is not None:
            return f"after the previous save, {late}; that submission was cancelled"
        try:
            point = self._frame_point(int(x), int(y))
            if point is None:
                return "the resolved point has no readable page"
            raw = point.scope.evaluate(
                _FORM_IDENTITY_AT_JS,
                {
                    "x": point.x,
                    "y": point.y,
                    "fillKey": self._fill_store_key,
                    "valueKey": self._fill_value_slot,
                },
            )
            if not isinstance(raw, dict):
                return "no control at the resolved point"
            observation = observation_from_page(raw.get("observation"))
            values = form_values_from_page(raw.get("observation"))
            changed = int(raw.get("changed", -1))
        except Exception:
            return "could not read the form at the resolved point"
        if changed < 0:
            return "could not read the form's field values"
        reason = verify_form_identity(
            identity, observation, changed_fields=changed, values=values
        )
        if reason is not None:
            return reason
        try:
            expected = point.scope.evaluate(
                _FORM_EXPECTED_JS,
                {"x": point.x, "y": point.y, "exempt": list(identity.exempt)},
            )
        except Exception:
            expected = None
        if not isinstance(expected, dict):
            return "could not read what the form would send"
        return self._arm_wire_check(expected_submission(expected, identity.exempt))

    # -- the wire check (openadapt_flow.wire_check) --------------------------

    def _arm_wire_check(
        self, submission: Optional[ExpectedSubmission], *, check: Any = None
    ) -> Optional[str]:
        """Hold the save's request at the network to the checked form.

        Until it is disarmed, every write request from any page of this
        browser context (a popup or new tab included), and a GET navigation
        to the form's address, goes through a
        :class:`~openadapt_flow.wire_check.WireCheck`: the checked submission
        goes once; anything else is aborted before it is sent. Connections
        that don't go through those routes are held in the page by a guard
        installed on the context (:func:`prepare_ws_guard`) that runs
        before any page script in every document: a WebSocket,
        WebTransport, RTCPeerConnection, Worker or SharedWorker constructed
        meanwhile is refused at construction, so it is never created, and a
        message sent on a WebSocket or RTCDataChannel already open is
        dropped; each is reported. The page-side hold is set before the
        click and released only when the outcome has been read
        (:meth:`_disarm_wire_check`). A save is refused before the click
        when a document on the page loaded before the guard (its scripts
        may hold the browser's own constructors), when the guard can't be
        kept in a frame, and when a dedicated worker runs (its WebSockets
        skip the guard); a worker that still starts is reported. Not held:
        a WebTransport session's streams opened before the hold, and a
        shared worker started before it.
        A service worker's requests skip routes, so a page a service
        worker controls is refused before the click (the runner's contexts
        block service workers), and one that starts meanwhile is reported.
        Returns why the save can't be held, or None once it is.
        """

        self._disarm_wire_check()
        context = self.page.context
        try:
            controlled = bool(context.service_workers) or bool(
                self.page.evaluate(
                    "() => !!(navigator.serviceWorker && navigator.serviceWorker.controller)"
                )
            )
        except Exception:  # noqa: BLE001
            return "could not tell whether a service worker controls the page"
        if controlled:
            return (
                "a service worker runs on this page, and its requests can't be "
                "checked; run with service workers blocked"
            )
        try:
            pages = list(context.pages)
            workers = any(page.workers for page in pages)
        except Exception:  # noqa: BLE001
            return "could not tell whether a worker runs on the page"
        if workers:
            # A worker's WebSockets skip the page's guard and its routes.
            return "a worker runs on this page, and its WebSockets can't be held"
        if check is None:
            check = WireCheck(submission=submission)

        def handler(route: Any) -> None:
            check.handle(route, proceed=route.fallback)

        # What the backend saw beside the requests it aborted.
        notes: list[str] = []

        def on_worker(_worker: Any) -> None:
            notes.append(
                "a service worker started while the save was held, and its "
                "requests can't be checked"
            )

        def on_page_worker(_worker: Any) -> None:
            # The page-side guard refuses new workers; one that still
            # started is reported.
            notes.append(
                "a worker started while the save was held, and its "
                "WebSockets can't be held"
            )

        context.route("**/*", handler)
        context.on("serviceworker", on_worker)
        for page in pages:
            try:
                page.on("worker", on_page_worker)
            except Exception:  # noqa: BLE001
                continue
            self._held_pages.append((page, on_page_worker))
        self._form_wire = (handler, check, on_worker, notes)
        # Hold the page side: documents loaded from now on start held, and
        # every open document is held now. The page decides at construction
        # time, so no socket's fate depends on when Python services it.
        hold = uuid.uuid4().hex
        self._ws_hold = hold
        self._ws_release = uuid.uuid4().hex + uuid.uuid4().hex
        commitment = hashlib.sha256(self._ws_release.encode()).hexdigest()
        self._ws_commitment = commitment
        try:
            self._ws_hold_script = context.add_init_script(
                _ws_guard_call(
                    self._ws_guard_key, None, False, "armed", hold, commitment
                )
            )
        except Exception:  # noqa: BLE001
            self._disarm_wire_check()
            return "could not hold the page's WebSockets"
        (_counts, late), unheld = self._ws_guard_frames("hold", commitment, on=True)
        if self._ws_guard_tampered:
            self._disarm_wire_check()
            return (
                "a page answered for the WebSocket guard, so saves in this "
                "browser can't be held"
            )
        if unheld:
            self._disarm_wire_check()
            return (
                "could not hold the WebSockets of a frame on the page, so "
                "the save can't be held"
            )
        if late:
            # Its scripts ran before the guard and may hold the browser's own
            # WebSocket, Worker or send: nothing here can stop those.
            self._disarm_wire_check()
            return (
                "the page loaded before the WebSocket guard was installed, so "
                "the save can't be held; open the page after the backend "
                "exists (reload it)"
            )
        return None

    @property
    def _ws_guard_tampered(self) -> bool:
        """Whether a page on this context answered for the guard. The
        secret may have reached page code, so no save on the context can be
        held from then on."""

        try:
            return getattr(self.page.context, "_oaflow_ws_guard_tampered", 0) is True
        except Exception:  # noqa: BLE001 - the context is gone
            return True

    @_ws_guard_tampered.setter
    def _ws_guard_tampered(self, value: bool) -> None:
        try:
            self.page.context._oaflow_ws_guard_tampered = bool(value)
        except Exception:  # noqa: BLE001
            pass

    def _ws_guard_frames(
        self, op: str, extra: str = "", *, on: bool
    ) -> tuple[tuple[tuple[int, int, int], int], int]:
        """Run ``op`` on the page-side guard for the current hold in every
        frame of every page of this context (installing the guard where the
        document predates it). Returns what it refused for the hold
        (sockets, workers, messages), how many documents were not guarded
        from their start, and how many frames it could not reach. ``on`` is
        whether the hold should be on afterwards.

        Each answer is checked against the guard's signature over the
        nonce, the operation and the result. One that fails, or that names a
        document already seen in this pass (an answer passed on from
        another document's guard), means something else answered for the
        guard, and no save on this browser is held from then on."""

        hold = self._ws_hold or ""
        sockets = workers = sends = late = unreached = 0
        docs: set[str] = set()
        try:
            pages = list(self.page.context.pages)
        except Exception:  # noqa: BLE001 - the context is gone
            return ((0, 0, 0), 0), 1
        for page in pages:
            try:
                frames = list(page.frames)
            except Exception:  # noqa: BLE001
                unreached += 1
                continue
            for frame in frames:
                nonce = uuid.uuid4().hex
                key = json.dumps(self._ws_guard_key)
                call = _ws_guard_call(
                    self._ws_guard_key,
                    self._ws_guard_late,
                    False,
                    op,
                    hold,
                    extra,
                    nonce,
                )
                try:
                    had, answer = frame.evaluate(
                        f"(() => {{ const had = {key} in globalThis; "
                        f"return [had, {call}]; }})()"
                    )
                except Exception:  # noqa: BLE001 - detached or closing
                    unreached += 1
                    continue
                if not (
                    isinstance(answer, list)
                    and len(answer) == 7
                    and all(isinstance(n, int) and n >= 0 for n in answer[:3])
                    and isinstance(answer[3], bool)
                    and isinstance(answer[4], str)
                    and isinstance(answer[5], bool)
                    and isinstance(answer[6], str)
                ):
                    if had:
                        # Something else is under the guard's name.
                        self._ws_guard_tampered = True
                    unreached += 1
                    continue
                c0, c1, c2, early, doc, is_on, mac = answer
                secret = self._ws_guard_proof if early else self._ws_guard_late
                # The hold must be bound to Python's commitment, not one the
                # page swapped in or took first.
                commitment = self._ws_commitment if is_on else ""
                signed = (
                    f"{secret}|{nonce}|{doc}|{op}|{hold}|{int(is_on)}|"
                    f"{commitment}|{c0},{c1},{c2}|{int(early)}"
                )
                relayed = doc in docs
                docs.add(doc)
                if relayed or mac != hashlib.sha256(signed.encode()).hexdigest():
                    self._ws_guard_tampered = True
                    late += 1
                    continue
                sockets += c0
                workers += c1
                sends += c2
                if not early:
                    late += 1
                elif is_on != on:
                    unreached += 1
        return ((sockets, workers, sends), late), unreached

    def _ws_guard_notes(self) -> list[str]:
        ((sockets, workers, sends), _late), _unreached = self._ws_guard_frames(
            "read", on=True
        )
        notes = []
        if sockets:
            notes.append(
                "the page opened a connection (WebSocket, WebTransport or "
                "WebRTC) while the save was held; it was refused before it "
                "connected"
            )
        if workers:
            notes.append(
                "the page started a worker while the save was held; it was "
                "refused before it ran"
            )
        if sends:
            notes.append(
                "the page sent a WebSocket or data channel message while the "
                "save was held; it was not sent"
            )
        return notes

    def _release_ws_guard(self) -> None:
        hold, self._ws_hold = self._ws_hold, None
        handle, self._ws_hold_script = self._ws_hold_script, None
        if hold is None:
            return
        context = self.page.context
        dispose = getattr(handle, "dispose", None)
        try:
            if callable(dispose):
                dispose()
            else:
                # Playwright before 1.5x can't remove an init script: a
                # later one marks this hold released for new documents.
                context.add_init_script(
                    _ws_guard_call(
                        self._ws_guard_key,
                        None,
                        False,
                        "released",
                        hold,
                        self._ws_release,
                    )
                )
        except Exception:  # noqa: BLE001 - the context is gone
            pass
        self._ws_hold = hold  # the release names it
        self._ws_guard_frames("release", self._ws_release, on=False)
        self._ws_hold, self._ws_release, self._ws_commitment = None, "", ""

    def _watch_websocket(self, ws: Any) -> None:
        def on_frame(_payload: Any) -> None:
            wire = self._form_wire
            if wire is not None:
                wire[3].append(
                    "the page sent a WebSocket message while the save was held"
                )

        ws.on("framesent", on_frame)

    def _disarm_wire_check(self) -> list[str]:
        wire = self._form_wire
        if wire is None:
            return []
        handler, check, on_worker, notes = wire
        reasons = _wire_reasons(check, notes + self._ws_guard_notes())
        # The page decides at construction, so releasing it is the last
        # step that can matter: nothing waits on Python to refuse a socket.
        self._release_ws_guard()
        held_pages, self._held_pages = self._held_pages, []
        for page, listener in held_pages:
            try:
                page.remove_listener("worker", listener)
            except Exception:  # noqa: BLE001 - the page is gone
                pass
        context = self.page.context
        try:
            context.unroute("**/*", handler)
            context.remove_listener("serviceworker", on_worker)
        except Exception:  # noqa: BLE001 - the context is gone
            pass
        self._form_wire = None
        return reasons

    def _check_dispatch_witness(
        self, scope: Any, witness: str, fingerprint: str, *, double: bool
    ) -> None:
        """Raise when the click's input reached anything but its target.

        A toast or modal can appear between the last check and the click, so
        the input lands on it. That is a possible unintended action: it is
        reported as delivery uncertainty (the runtime reconciles, never
        retries). When the page navigated away on the click, the witness is
        gone with it; the pre-dispatch checks then stand alone, as before.
        """

        try:
            seen = scope.evaluate(
                "key => { const r = window[key]; return r ? r() : null; }", witness
            )
        except Exception:  # noqa: BLE001 - the document went away on the click
            return
        if seen is None:
            return  # a new document: the click navigated
        if not seen or not all(bool(e.get("hit")) for e in seen):
            raise ActionDeliveryUncertain(
                operation="dom_double_click" if double else "dom_click",
                native=False,
                target_fingerprint=fingerprint,
                cause_type="InputLandedElsewhere",
            )

    def interruption_text(
        self, locator: Optional[StructuralLocator], texts: Sequence[str]
    ) -> Optional[dict[str, str]]:
        """The whole interruption: ``{text, title, window}`` of the dialog,
        banner or toast that holds ``locator``'s control, or, with no
        locator, of the one visible dialog that shows every one of
        ``texts``. None when there is no such single container."""

        try:
            if locator is None:
                found = self.page.evaluate(
                    f"texts => ({_INTERRUPTION_TEXT_JS})(null, texts)", list(texts)
                )
            else:
                resolved = self._locator_with_scope(locator)
                if resolved is None:
                    return None
                _scope, loc = resolved
                if loc.count() != 1:
                    return None
                found = loc.evaluate(_INTERRUPTION_TEXT_JS, list(texts))
        except Exception:  # noqa: BLE001 - unreadable means unproven
            return None
        if not isinstance(found, dict):
            return None
        return {k: str(found.get(k) or "") for k in ("text", "title", "window")}

    def structural_control_is(
        self,
        locator: StructuralLocator,
        handle: StructuralHandle,
        *,
        role: str,
        name: str,
    ) -> bool:
        """Whether the element ``handle`` is bound to is the one control in
        its scope with ARIA ``role`` and exact accessible ``name``.

        Uses the browser's own accessible-name computation (Playwright's
        ``get_by_role(..., exact=True)``), so a selector that resolves to a
        control named something else is told apart from the declared one.
        Does not consume the handle. Any doubt (a stale handle, no match, more
        than one, a different element, an error) is False.
        """

        try:
            guard = self._structural_tokens.get(handle.target_fingerprint or "")
            if guard is None or tuple(locator.frame_path or ()) != guard.frame_path:
                return False
            bound = self._token_locator(guard.token, guard.scope)
            named = guard.scope.get_by_role(role, name=name, exact=True)
            if bound.count() != 1 or named.count() != 1:
                return False
            other = named.element_handle(timeout=1000)
            if other is None:
                return False
            try:
                return bool(bound.evaluate("(el, other) => el === other", other))
            finally:
                other.dispose()
        except Exception:  # noqa: BLE001 - unreadable means unproven
            return False

    @contextlib.contextmanager
    def structural_label_guard(
        self,
        locator: StructuralLocator,
        handle: StructuralHandle,
        *,
        role: str,
        name: str,
    ) -> Iterator["LabelGuardReport"]:
        """Keep the control's checked label for the whole click.

        Arms the document's click guard (:data:`_CLICK_GUARD_JS`) on the
        element ``handle`` is bound to, after checking once more that it is
        the one control with ``role`` and ``name``
        (:meth:`structural_control_is`). While the ``with`` body clicks, any
        change to the element, the nodes its ``aria-labelledby`` and
        ``aria-describedby`` name, its labels, or a stylesheet, and any input
        that is not on the element, blocks the press and the click before a
        page listener sees them, and is recorded. A guard that can't arm
        sets ``refusal`` and the body must not act. After the body,
        ``violations`` lists what was blocked; a guard that can't be read
        afterwards counts as a violation.
        """

        report = LabelGuardReport()
        guard = self._structural_tokens.get(handle.target_fingerprint or "")
        key = _click_guard_key(self.page.context)
        if guard is None or key is None:
            report.refusal = "the click guard can't be armed for this control"
            yield report
            return
        if not self.structural_control_is(locator, handle, role=role, name=name):
            report.refusal = f"the control is no longer the {role} {name!r}"
            yield report
            return
        secret = uuid.uuid4().hex
        try:
            armed = guard.scope.evaluate(
                "(x) => { const g = window[x[0]];"
                " return g ? g.arm(x[1], x[2]) : 'refused: this document has no click"
                " guard (it loaded before the guard was installed)'; }",
                [key, self._token_attribute(guard.token), secret],
            )
        except Exception as exc:  # noqa: BLE001 - no guard, no click
            armed = f"refused: arming failed ({type(exc).__name__})"
        if armed != "ok":
            reason = (
                armed[len("refused: ") :]
                if isinstance(armed, str) and armed.startswith("refused: ")
                else None
            )
            report.refusal = f"the click guard did not arm: {reason or 'unknown'}"
            yield report
            return
        try:
            yield report
        finally:
            try:
                seen = guard.scope.evaluate(
                    "(x) => { const g = window[x[0]];"
                    " return g ? g.finish(x[1]) : null; }",
                    [key, secret],
                )
            except Exception:  # noqa: BLE001 - the document went away
                seen = None
            # The guard answers with a string it built itself, so nothing the
            # page patched (toJSON, Array methods) can shape the answer.
            try:
                seen = json.loads(seen) if isinstance(seen, str) else None
            except ValueError:
                seen = None
            if (
                not isinstance(seen, dict)
                or seen.get("ok") is not True
                or not isinstance(seen.get("violations"), list)
            ):
                report.violations.append(
                    "the click guard could not be read after the click"
                )
            else:
                report.violations.extend(str(v) for v in seen.get("violations") or ())
                report.events = [str(e) for e in seen.get("events") or ()]

    @contextlib.contextmanager
    def write_fence(self) -> Iterator["WriteFenceReport"]:
        """Run the ``with`` body while nothing on the page can write.

        The same hold as a checked save (:meth:`_arm_wire_check`), with no
        submission allowed: every write request from any page of the context
        is aborted before it leaves, and a WebSocket, worker or message sent
        meanwhile is refused in the page. Each is reported. A fence that
        can't go up sets ``refusal`` and the body must not act. Used around
        the dismissal of an interruption
        (:mod:`openadapt_flow.runtime.effect_watch`).
        """

        report = WriteFenceReport()
        if self._form_wire is not None:
            report.refusal = "a save is already held on this page"
            yield report
            return
        check = WireCheck()
        context = self.page.context

        def on_request(request: Any) -> None:
            try:
                parts = urlsplit(request.url)
                report.requests.append(
                    f"{str(request.method).upper()} {parts.path or '/'}"
                )
            except Exception:  # noqa: BLE001 - a request this can't read
                report.requests.append("? (a request that could not be read)")

        try:
            context.on("request", on_request)
        except Exception:  # noqa: BLE001 - no request log, no proof
            report.refusal = "the fence could not log the page's requests"
            yield report
            return
        refusal = self._arm_wire_check(None, check=check)
        if refusal is not None:
            report.refusal = refusal
            try:
                context.remove_listener("request", on_request)
            except Exception:  # noqa: BLE001
                pass
            yield report
            return
        try:
            yield report
            # Let anything the action queued reach the hold while it is up.
            self.wait_form_submit_guard(WRITE_FENCE_TAIL_MS)
        finally:
            report.attempts.extend(self._disarm_wire_check())
            # A write the check let through is still a write.
            report.attempts.extend(f"{sent} left the page" for sent in check.sent)
            try:
                context.remove_listener("request", on_request)
            except Exception:  # noqa: BLE001 - the context is gone
                pass

    def wait_form_submit_guard(self, ms: int) -> None:
        """Let the page and the wire check run for ``ms`` milliseconds."""

        try:
            self.page.wait_for_timeout(ms)
        except Exception:  # noqa: BLE001 - the page is gone
            time.sleep(ms / 1000)

    def form_submit_guard_refusal(self, *, disarm: bool = False) -> Optional[str]:
        """Why the wire check refused a request so far, or None. ``disarm``
        also removes it."""

        wire = self._form_wire
        if wire is None:
            return None
        if disarm:
            reasons = self._disarm_wire_check()
        else:
            reasons = _wire_reasons(wire[1], wire[3] + self._ws_guard_notes())
        return "; ".join(dict.fromkeys(reasons)) if reasons else None

    @property
    def form_submit_guard_armed(self) -> bool:
        return self._form_wire is not None

    def cancel_form_submit_guard(self) -> Optional[str]:
        """Read the wire check's last refusals and disarm it."""

        return self.form_submit_guard_refusal(disarm=True)

    def form_values_at(self, x: int, y: int) -> Optional[dict[str, Any]]:
        """RECORD-TIME: the values of the form's fields the demonstration did
        not type into, for the control at a point (see
        :func:`~openadapt_flow.submit_binding.form_values_record`), or None.
        Plaintext for the recording only; the compiler keeps salted digests.
        Never raises.
        """

        try:
            raw = self._observe_submit_binding(x, y)
            values = form_values_from_page(raw.get("observation")) if raw else None
        except Exception:
            return None
        return form_values_record(values) if values is not None else None

    def _focused_element_call(
        self,
        js: str,
        *,
        arg: Any = None,
        with_arg: bool = False,
        frame_path_out: Optional[list[str]] = None,
        box_out: Optional[dict[str, float]] = None,
    ) -> Any:
        """Evaluate ``js`` on the exactly bound focused element (see above).

        Returns the raw result, or None on any frame mismatch or failure.
        ``frame_path_out``, when given, receives the frame chain the focused
        element is in (outermost first; empty in the top document).
        ``box_out``, when given, receives the element's bounding box in
        top-document viewport pixels.
        """

        scope: Any = self.page
        frame_path: list[str] = []
        try:
            for _depth in range(9):
                focused = scope.evaluate_handle(
                    "() => document.activeElement"
                ).as_element()
                if focused is None:
                    return None
                candidate = None
                try:
                    # Tag, selector and the selector's uniqueness in one call
                    # (see _FRAME_BOUNDARY_JS); no point, so no projection.
                    boundary = focused.evaluate(_FRAME_BOUNDARY_JS, None)
                    tag = boundary.get("tag") if isinstance(boundary, dict) else None
                    if tag not in {"iframe", "frame"}:
                        box = focused.bounding_box()
                        if not isinstance(box, dict) or not self._frame_chain_matches(
                            scope, tuple(frame_path), box
                        ):
                            return None
                        if frame_path_out is not None:
                            frame_path_out[:] = frame_path
                        if box_out is not None:
                            box_out.clear()
                            box_out.update(box)
                        if with_arg:
                            return focused.evaluate(js, arg)
                        return focused.evaluate(js)
                    if len(frame_path) >= 8:
                        return None
                    selector = boundary.get("selector")
                    if (
                        not isinstance(selector, str)
                        or not selector
                        or len(selector) > 512
                    ):
                        return None
                    unique = boundary.get("unique")
                    if unique is False:
                        return None
                    if unique is not True:
                        matches = scope.locator(selector)
                        if matches.count() != 1:
                            return None
                        candidate = matches.element_handle()
                        if candidate is None or not focused.evaluate(
                            "(el, expected) => el === expected", candidate
                        ):
                            return None
                    child = focused.content_frame()
                    if child is None:
                        return None
                    frame_path.append(selector)
                    scope = child
                finally:
                    if candidate is not None:
                        candidate.dispose()
                    focused.dispose()
            return None
        except Exception:
            return None

    # -- structural action (openadapt_flow.backend.StructuralActionBackend) --

    def _frame_point(self, x: int, y: int) -> Optional[_FramePoint]:
        """Follow the actual hit-tested frame chain and project into its document.

        At each document boundary ``elementFromPoint`` must return the exact
        iframe/frame element we descend through. Hidden, occluded, and
        ``pointer-events:none`` frames therefore cannot contribute structural
        evidence. Entering frame content fails closed if the selector,
        positive axis-aligned transform, or child-frame mapping cannot be
        proven; it never falls back to the parent document.
        """

        scope: Any = self.page
        local_x = float(x)
        local_y = float(y)
        path: list[str] = []
        for _depth in range(9):
            hit = None
            candidate = None
            try:
                # The tag first, without a handle: most descents end in a
                # document whose hit is not a frame, and that answer needs
                # nothing else (the point and scope are the result).
                tag = scope.evaluate(_HIT_TAG_JS, [local_x, local_y])
                if tag is None:
                    return None
                if tag not in {"iframe", "frame"}:
                    return _FramePoint(scope, local_x, local_y, tuple(path))
                hit = scope.evaluate_handle(
                    "([px, py]) => document.elementFromPoint(px, py)",
                    [local_x, local_y],
                ).as_element()
                if hit is None:
                    return None
                # Everything this boundary needs from the frame element, in
                # one call. The projection re-checks that the element is
                # still the hit, so a page that changed between the two calls
                # is judged on the element actually there.
                boundary = hit.evaluate(_FRAME_BOUNDARY_JS, [local_x, local_y])
                if not isinstance(boundary, dict):
                    return None
                if boundary.get("tag") not in {"iframe", "frame"}:
                    return _FramePoint(scope, local_x, local_y, tuple(path))
                projection = boundary.get("projection")
                if not isinstance(projection, dict):
                    return None
                # A hit on the frame's border belongs to the parent document.
                if projection.get("inside") is not True:
                    return _FramePoint(scope, local_x, local_y, tuple(path))
                if len(path) >= 8:
                    return None
                selector = boundary.get("selector")
                if not isinstance(selector, str) or not selector or len(selector) > 512:
                    return None
                unique = boundary.get("unique")
                if unique is False:
                    return None
                if unique is not True:
                    # A shadow root in the document: Playwright's engine may
                    # match more than the native query, so ask it.
                    matches = scope.locator(selector)
                    if matches.count() != 1:
                        return None
                    candidate = matches.element_handle()
                    if candidate is None or not hit.evaluate(
                        "(el, candidate) => el === candidate", candidate
                    ):
                        return None
                child = hit.content_frame()
                if child is None:
                    return None
                size = boundary.get("child")
                if isinstance(size, list) and len(size) == 2:
                    child_width, child_height = size
                else:
                    child_width, child_height = child.evaluate(
                        "() => [window.innerWidth, window.innerHeight]"
                    )
                next_x = float(projection["x"])
                next_y = float(projection["y"])
                if not (
                    0 <= next_x < float(child_width)
                    and 0 <= next_y < float(child_height)
                ):
                    return None
                path.append(selector)
                scope = child
                local_x = next_x
                local_y = next_y
            except Exception:
                return None
            finally:
                if candidate is not None:
                    candidate.dispose()
                if hit is not None:
                    hit.dispose()
        return None

    def _resolve_scope(self, frame_path: tuple[str, ...]) -> Optional[Any]:
        scope: Any = self.page
        for frame_selector in frame_path:
            frame_elements = scope.locator(frame_selector)
            count = frame_elements.count()
            if count == 0:
                return None
            if count != 1:
                raise StructuralResolutionRefused(
                    "DOM frame path is ambiguous: "
                    f"selector={frame_selector!r}, candidate_count={count}"
                )
            handle = frame_elements.element_handle()
            if handle is None:
                return None
            child = handle.content_frame()
            if child is None:
                return None
            scope = child
        return scope

    def _frame_chain_matches(
        self,
        scope: Any,
        frame_path: tuple[str, ...],
        box: dict[str, Any],
    ) -> bool:
        """Re-prove the exact hit-tested frame chain at a target box center."""

        try:
            x = int(round(float(box["x"]) + float(box["width"]) / 2))
            y = int(round(float(box["y"]) + float(box["height"]) / 2))
        except (KeyError, TypeError, ValueError):
            return False
        point = self._frame_point(x, y)
        return bool(
            point is not None
            and point.scope == scope
            and point.frame_path == frame_path
        )

    def _locator_with_scope(self, locator: StructuralLocator) -> tuple[Any, Any] | None:
        frame_path = tuple(locator.frame_path or ())
        scope = self._resolve_scope(frame_path)
        if scope is None:
            return None
        if locator.selector:
            return scope, scope.locator(locator.selector)
        if locator.role and locator.name:
            return scope, scope.get_by_role(locator.role, name=locator.name, exact=True)
        return None

    def structural_locator_at(self, x: int, y: int) -> Optional[StructuralLocator]:
        """Return a stable DOM locator for the element under (x, y).

        Walks from ``document.elementFromPoint`` to the nearest ACTIONABLE
        element (the control a user clicks) and derives a stable identity for
        it: a unique ``#id`` selector when available, else the element's ARIA
        ``role`` + accessible ``name``. Returns None when neither a unique id
        nor a role+name can be formed (the step then relies on the visual
        anchor). Coordinate space matches :meth:`click`.
        """
        try:
            point = self._frame_point(int(x), int(y))
            if point is None:
                return None
            result = point.scope.evaluate(
                _STRUCTURAL_LOCATOR_AT_JS,
                [point.x, point.y],
            )
        except Exception:
            return None
        if not result:
            return None
        return StructuralLocator(
            selector=result.get("selector"),
            frame_path=list(point.frame_path) or None,
            role=result.get("role"),
            name=result.get("name"),
        )

    def section_context_at(self, x: int, y: int) -> Optional[dict[str, Any]]:
        """The form section around the element under (x, y), or None.

        Runs :data:`openadapt_flow.section_capture.SECTION_CONTEXT_JS` on the
        actionable element: the nearest legend, accordion or tab header,
        dialog, landmark or heading. Display metadata for named sections only.
        """
        from openadapt_flow.section_capture import SECTION_CONTEXT_JS

        try:
            point = self._frame_point(int(x), int(y))
            if point is None:
                return None
            result = point.scope.evaluate(
                "([px, py]) => { const el = document.elementFromPoint(px, py);"
                " if (!el) return null; const target = el.closest("
                "'button, a[href], input, select, textarea, [role]') || el;"
                f" return ({SECTION_CONTEXT_JS})(target); }}",
                [point.x, point.y],
            )
        except Exception:
            return None
        if not isinstance(result, dict) or not isinstance(result.get("text"), str):
            return None
        out: dict[str, Any] = {"kind": result.get("kind"), "text": result["text"]}
        if result.get("header") is True:
            out["header"] = True
        return out

    def locate_structural(
        self, locator: StructuralLocator
    ) -> Optional[StructuralHandle]:
        """Locate ``locator``'s element in the live DOM; return its center.

        Resolves by the recorded ``selector`` first, else by ``role`` +
        ``name``. Requires a UNIQUE, on-screen, UNOCCLUDED match. A missing
        element (or a transparent one, ``opacity: 0``) returns None.
        Ambiguity raises ``StructuralResolutionRefused``; one candidate that
        is covered, off-viewport, zero-sized or outside its recorded frame
        chain raises ``StructuralElementNotActionable``. Neither may fall
        through to a weaker pixel match.
        The returned handle binds an opaque one-shot token to the exact Element
        and its enclosing-row identity for same-operation delivery.
        """
        try:
            resolved = self._locator_with_scope(locator)
            if resolved is None:
                return None
            scope, loc = resolved
            candidate_count = loc.count()
            if candidate_count == 0:
                return None
            if candidate_count != 1:
                raise StructuralResolutionRefused(
                    f"DOM locator is ambiguous: candidate_count={candidate_count}"
                )
            # The box and the hit-tested frame chain are checked once, after
            # the element is bound below: the same test, later, so nothing
            # that changes in between can slip through.
            token = uuid.uuid4().hex
            try:
                observed = loc.evaluate(
                    _BIND_STRUCTURAL_TARGET_JS,
                    {
                        "storeKey": self._structural_store_key,
                        "tokenAttribute": self._token_attribute(token),
                        "token": token,
                        "requireRowIdentity": False,
                    },
                )
                box = loc.bounding_box()
                if not isinstance(box, dict):
                    self._cleanup_guard(token, scope)
                    raise StructuralElementNotActionable(
                        "DOM candidate is not rendered or has no bounding box"
                    )
                if float(box["width"]) <= 0 or float(box["height"]) <= 0:
                    self._cleanup_guard(token, scope)
                    raise StructuralElementNotActionable(
                        f"DOM candidate has non-positive dimensions: {box['width']}x{box['height']}"
                    )
                point = (
                    int(round(float(box["x"]) + float(box["width"]) / 2)),
                    int(round(float(box["y"]) + float(box["height"]) / 2)),
                )
                vw, vh = self.viewport
                if not (0 <= point[0] < vw and 0 <= point[1] < vh):
                    self._cleanup_guard(token, scope)
                    raise StructuralElementNotActionable(
                        f"DOM candidate center is outside the viewport: point={point}, viewport=({vw}, {vh})"
                    )
                if not isinstance(observed, dict) and loc.evaluate(_TRANSPARENT_JS):
                    # A transparent control laid over its own visible box (a
                    # styled checkbox, radio, switch or file input) never
                    # binds, and can't be shown covered either. It keeps the
                    # visual ladder, as before.
                    self._cleanup_guard(token, scope)
                    return None
                if not isinstance(observed, dict) or not self._frame_chain_matches(
                    scope, tuple(locator.frame_path or ()), box
                ):
                    self._cleanup_guard(token, scope)
                    raise StructuralElementNotActionable(
                        "DOM candidate is covered or outside its recorded frame chain"
                    )
                # The handle's region is the target's VISIBLE box: its
                # bounding box clipped to the viewport. A control that runs a
                # few pixels past the viewport edge (a full-width section
                # header at the bottom of the screen) is still evidenced only
                # by the part the retained frame shows; the center point was
                # already required to be inside the viewport above.
                bx = int(round(float(box["x"])))
                by = int(round(float(box["y"])))
                bw = int(round(float(box["width"])))
                bh = int(round(float(box["height"])))
                x0, y0 = max(0, bx), max(0, by)
                x1, y1 = min(vw, bx + bw), min(vh, by + bh)
                if x1 <= x0 or y1 <= y0:
                    self._cleanup_guard(token, scope)
                    raise StructuralElementNotActionable(
                        "DOM candidate visible region clipped to viewport is empty"
                    )
                region = (x0, y0, x1 - x0, y1 - y0)
            except Exception:
                self._cleanup_guard(token, scope)
                raise
            fingerprint = hashlib.sha256(token.encode("ascii")).hexdigest()
            # Bound Python-side token retention. Page-side entries are weak and
            # disappear with their DOM nodes; an evicted token is unusable.
            if len(self._structural_tokens) >= 128:
                evicted = self._structural_tokens.pop(
                    next(iter(self._structural_tokens))
                )
                self._cleanup_guard(evicted.token, evicted.scope)
            self._structural_tokens[fingerprint] = _StructuralGuard(
                token=token,
                scope=scope,
                frame_path=tuple(locator.frame_path or ()),
            )
            return StructuralHandle(
                point=point,
                region=region,
                target_fingerprint=fingerprint,
                supported_operations=["dom_click", "dom_double_click", "dom_drag"],
            )
        except StructuralResolutionRefused:
            raise
        except Exception:
            return None

    def structural_offscreen(self, locator: StructuralLocator) -> Optional[bool]:
        """True only when ``locator`` names exactly one rendered element whose
        center lies outside the viewport (it exists, but isn't scrolled into
        view yet). None when that can't be shown: missing, ambiguous, hidden,
        or any error. Never raises.
        """
        try:
            resolved = self._locator_with_scope(locator)
            if resolved is None:
                return None
            _scope, loc = resolved
            if loc.count() != 1:
                return None
            box = loc.bounding_box()
            if (
                not isinstance(box, dict)
                or float(box["width"]) <= 0
                or float(box["height"]) <= 0
            ):
                return None
            cx = float(box["x"]) + float(box["width"]) / 2
            cy = float(box["y"]) + float(box["height"]) / 2
            vw, vh = self.viewport
            return not (0 <= cx < vw and 0 <= cy < vh) or None
        except Exception:
            return None

    def _locator(self, locator: StructuralLocator) -> Any:
        resolved = self._locator_with_scope(locator)
        return None if resolved is None else resolved[1]

    @staticmethod
    def _token_attribute(token: str) -> str:
        return f"{_TOKEN_ATTRIBUTE_PREFIX}{token}"

    def _cleanup_guard(self, token: str, scope: Any = None) -> None:
        scope = self.page if scope is None else scope
        try:
            scope.evaluate(
                _CLEAN_GUARD_JS,
                {
                    "storeKey": self._structural_store_key,
                    "tokenAttribute": self._token_attribute(token),
                    "token": token,
                },
            )
        except Exception:
            # Navigation destroys the page-local store and is cleanup itself.
            pass

    def _cancel_structural_guards(self) -> None:
        """Clean element-resolution guards no keyboard action will consume."""

        guards = list(self._structural_tokens.values())
        self._structural_tokens.clear()
        for guard in guards:
            self._cleanup_guard(guard.token, guard.scope)

    def cancel_pending_structural_guards(self) -> None:
        """Discard handles that an immediate fresh re-resolution replaces."""

        self._cancel_structural_guards()

    def _token_locator(self, token: str, scope: Any = None) -> Any:
        scope = self.page if scope is None else scope
        return scope.locator(f"[{self._token_attribute(token)}]")

    def _guard_is_current(
        self,
        locator: Any,
        token: str,
        *,
        require_focused: bool = False,
    ) -> bool:
        try:
            return bool(
                locator.evaluate(
                    _GUARD_CURRENT_JS,
                    {
                        "storeKey": self._structural_store_key,
                        "tokenAttribute": self._token_attribute(token),
                        "token": token,
                        "requireFocused": require_focused,
                    },
                )
            )
        except Exception:
            return False

    def _point_guard_is_current(
        self,
        guard: _CoordinateGuard | _KeyboardGuard,
        locator: Any,
        *,
        require_focused: bool = False,
    ) -> bool:
        """Re-prove a top-level point, child scope, token, and live context."""

        if not self._context_guard_is_current(guard):
            return False
        current = self._frame_point(*guard.point)
        if (
            current is None
            or current.scope != guard.scope
            or current.frame_path != guard.frame_path
            or not math.isclose(
                current.x, guard.local_point[0], rel_tol=0.0, abs_tol=1e-6
            )
            or not math.isclose(
                current.y, guard.local_point[1], rel_tol=0.0, abs_tol=1e-6
            )
        ):
            return False
        try:
            return bool(
                locator.count() == 1
                and self._guard_is_current(
                    locator,
                    guard.token,
                    require_focused=require_focused,
                )
                and locator.evaluate(
                    _GUARD_CONTAINS_POINT_JS,
                    [current.x, current.y],
                )
            )
        except Exception:
            return False

    def _native_select_args(self, binding: _NativeSelectBinding) -> dict[str, Any]:
        guard = binding.guard
        return {
            "storeKey": self._structural_store_key,
            "tokenAttribute": self._token_attribute(guard.token),
            "token": guard.token,
            "selector": binding.selector,
            "framePath": list(guard.frame_path),
            "context": guard.context,
            "options": binding.options,
            "value": binding.value,
            "label": binding.label,
            "fillKey": self._fill_store_key,
            "valueKey": self._fill_value_slot,
        }

    def begin_native_select(
        self, x: Optional[int] = None, y: Optional[int] = None
    ) -> Optional[str]:
        """Retain a focused select, or the exact unfocused select at a point."""

        token = uuid.uuid4().hex
        frame_path: list[str] = []
        args: dict[str, Any] = {
            "storeKey": self._structural_store_key,
            "tokenAttribute": self._token_attribute(token),
            "token": token,
            "fillKey": self._fill_store_key,
        }
        if x is None and y is None:
            observed = self._focused_element_call(
                _NATIVE_SELECT_CAPTURE_JS,
                arg=args,
                with_arg=True,
                frame_path_out=frame_path,
            )
        elif x is not None and y is not None:
            point = self._frame_point(x, y)
            if point is None:
                return None
            frame_path = list(point.frame_path)
            try:
                observed = point.scope.evaluate(
                    _NATIVE_SELECT_CAPTURE_AT_JS, {**args, "x": point.x, "y": point.y}
                )
            except Exception:
                observed = None
        else:
            return None
        retained = False
        try:
            if not isinstance(observed, dict):
                return None
            scope = self._resolve_scope(tuple(frame_path))
            if scope is None:
                return None
            binding = _NativeSelectBinding(
                guard=_StructuralGuard(token, scope, tuple(frame_path)),
                selector=observed["selector"],
                options=observed["options"],
                value=observed["value"],
                label=observed["label"],
            )
            # Bound retention even if a recorder abandons a pending pair.
            if len(self._native_select_captures) >= 16:
                self.cancel_native_select(next(iter(self._native_select_captures)))
            self._native_select_captures[token] = binding
            retained = True
            return token
        except Exception:
            return None
        finally:
            if not retained:
                # A frame selector can become ambiguous after the page-local
                # bind. Clean this token even if its original scope no longer
                # resolves; navigation itself disposes detached documents.
                try:
                    for frame in self.page.frames:
                        self._cleanup_guard(token, frame)
                except Exception:
                    pass

    def begin_native_select_at(self, x: int, y: int) -> Optional[str]:
        """Observe an exact native control before a recorded pointer gesture."""

        return self.begin_native_select(x, y)

    def continue_native_select(self, token: str) -> bool:
        """Prove the recorded click retained control, census and selected value."""

        binding = self._native_select_captures.get(token)
        if binding is None:
            return False
        guard = binding.guard
        try:
            loc = self._token_locator(guard.token, guard.scope)
            if loc.count() != 1:
                return False
            box = loc.bounding_box()
            if not isinstance(box, dict) or not self._frame_chain_matches(
                guard.scope, guard.frame_path, box
            ):
                return False
            return bool(
                loc.evaluate(
                    _NATIVE_SELECT_CONTINUE_JS, self._native_select_args(binding)
                )
            )
        except Exception:
            return False

    def cancel_native_select(self, token: str) -> None:
        """Discard one recording observation without input."""

        binding = self._native_select_captures.pop(token, None)
        if binding is not None:
            self._cleanup_guard(binding.guard.token, binding.guard.scope)

    def finish_native_select(self, token: str) -> Optional[dict[str, Any]]:
        """Read the same control after Enter; changed controls/censuses refuse."""

        binding = self._native_select_captures.pop(token, None)
        if binding is None:
            return None
        guard = binding.guard
        value_before, label_before = binding.value, binding.label
        try:
            loc = self._token_locator(guard.token, guard.scope)
            if loc.count() != 1:
                return None
            box = loc.bounding_box()
            if not isinstance(box, dict) or not self._frame_chain_matches(
                guard.scope, guard.frame_path, box
            ):
                return None
            observed = loc.evaluate(
                _NATIVE_SELECT_CURRENT_JS, self._native_select_args(binding)
            )
            if not isinstance(observed, dict):
                return None
            # Apply the same duplicate/disabled/label rules as replay.
            contract = NativeSelectContract.model_validate(observed)
            if (
                not isinstance(value_before, str)
                or not isinstance(label_before, str)
                or contract.value == value_before
            ):
                return None
            binding.value, binding.label = contract.value, contract.label
            observed = loc.evaluate(
                _NATIVE_SELECT_COMMIT_OBSERVATION_JS, self._native_select_args(binding)
            )
            if not isinstance(observed, dict):
                return None
            return {
                **observed,
                "value_before": value_before,
                "label_before": label_before,
                "selector": binding.selector,
                "frame_path": list(guard.frame_path),
            }
        except Exception:
            return None
        finally:
            self._cleanup_guard(guard.token, guard.scope)

    def select_native_option_guarded(
        self,
        contract: NativeSelectContract,
        *,
        locator: StructuralLocator,
        handle: StructuralHandle,
    ) -> ActionDeliveryReceipt:
        """Select one exact option using a consumed structural resolution."""

        previous = self._native_selected_proof
        self._native_selected_proof = None
        if previous is not None:
            self._cleanup_guard(previous.guard.token, previous.guard.scope)
        fingerprint = handle.target_fingerprint
        guard = self._structural_tokens.pop(fingerprint or "", None)
        if guard is None or not fingerprint:
            raise StructuralResolutionRefused(
                "native selection requires a fresh handle"
            )
        retain = False
        try:
            if not isinstance(contract, NativeSelectContract) or not locator.selector:
                raise StructuralResolutionRefused(
                    "native selection requires an exact contract"
                )
            resolved = self._locator_with_scope(locator)
            if resolved is None:
                raise StructuralResolutionRefused(
                    "native selection target is unavailable"
                )
            scope, loc = resolved
            if (
                scope != guard.scope
                or tuple(locator.frame_path or ()) != guard.frame_path
                or not self._context_guard_is_current(guard)
                or loc.count() != 1
                or not self._guard_is_current(loc, guard.token)
            ):
                raise StructuralResolutionRefused(
                    "native selection target or context changed"
                )
            box = loc.bounding_box()
            if not isinstance(box, dict) or not self._frame_chain_matches(
                scope, guard.frame_path, box
            ):
                raise StructuralResolutionRefused(
                    "native selection frame chain changed"
                )
            binding = _NativeSelectBinding(
                guard=guard,
                selector=locator.selector,
                options=[option.model_dump() for option in contract.options],
                value=contract.value,
                label=contract.label,
            )
            self._assert_qualification_environment_current()
            receipt_fingerprint = structural_resolution_fingerprint(locator, handle)
            # The binding is independent of resolver tokens created during
            # post-action verification. Keep it even if delivery is uncertain.
            self._native_selected_proof = binding
            retain = True
            try:
                result = loc.evaluate(
                    _NATIVE_SELECT_DELIVER_JS, self._native_select_args(binding)
                )
            except Exception as exc:
                raise ActionDeliveryUncertain(
                    operation="guarded_dom_select",
                    native=False,
                    target_fingerprint=receipt_fingerprint,
                    cause_type=type(exc).__name__,
                ) from exc
            status = result.get("status") if isinstance(result, dict) else None
            if status == "refused":
                retain = False
                self._native_selected_proof = None
                raise StructuralResolutionRefused(
                    "native selection failed its atomic guard"
                )
            if status != "delivered":
                raise ActionDeliveryUncertain(
                    operation="guarded_dom_select",
                    native=False,
                    target_fingerprint=receipt_fingerprint,
                    cause_type="SelectionContinuityLost",
                )
            return ActionDeliveryReceipt(
                receipt_id=f"playwright-{uuid.uuid4().hex}",
                operation="guarded_dom_select",
                native=False,
                target_fingerprint=receipt_fingerprint,
                selection_value_sha256=hashlib.sha256(
                    contract.value.encode("utf-8")
                ).hexdigest(),
                selection_commit_key=None,
                delivered_at=datetime.now(timezone.utc).isoformat(),
            )
        except (ActionDeliveryUncertain, StructuralResolutionRefused):
            raise
        except Exception as exc:
            raise StructuralResolutionRefused(
                "native selection unavailable before dispatch"
            ) from exc
        finally:
            if not retain:
                self._cleanup_guard(guard.token, guard.scope)

    def native_selected_option_at(self, x: int, y: int) -> Optional[dict[str, Any]]:
        """Consume proof of the selected value on the original delivered node."""

        binding = self._native_selected_proof
        self._native_selected_proof = None
        if binding is None:
            return None
        guard = binding.guard
        try:
            point = self._frame_point(x, y)
            if (
                point is None
                or point.scope != guard.scope
                or point.frame_path != guard.frame_path
                or not self._context_guard_is_current(guard)
            ):
                return None
            loc = self._token_locator(guard.token, guard.scope)
            if loc.count() != 1 or not loc.evaluate(
                "(el, p) => document.elementFromPoint(p[0], p[1]) === el",
                [point.x, point.y],
            ):
                return None
            observed = loc.evaluate(
                _NATIVE_SELECT_CURRENT_JS, self._native_select_args(binding)
            )
            if (
                not isinstance(observed, dict)
                or observed.get("value") != binding.value
                or observed.get("label") != binding.label
            ):
                return None
            return {
                **observed,
                "selector": binding.selector,
                "frame_path": list(guard.frame_path),
            }
        except Exception:
            return None
        finally:
            self._cleanup_guard(guard.token, guard.scope)

    def act_structural(
        self,
        locator: StructuralLocator,
        handle: StructuralHandle,
        *,
        double: bool = False,
    ) -> ActionDeliveryReceipt:
        """Atomically verify and click the exact DOM target resolved earlier.

        A strict locator must still resolve to the token-bound Element and its
        unchanged complete bounded DOM descriptor. The same checks are repeated
        after Playwright's actionability trial and immediately before the real
        input, so transient framework presentation churn is admitted only when
        the exact same Element and DOM state have been restored. The final
        action is a Playwright click/dblclick on that unique random-token
        locator, preserving Playwright's native pointer sequence rather than
        synthesizing DOM events. A replacement element, lasting hidden
        attribute change, or changed record row is a refusal, never a coordinate
        fallback.
        """

        fingerprint = handle.target_fingerprint
        if not fingerprint:
            raise StructuralResolutionRefused(
                "guarded DOM actuation requires a target fingerprint"
            )
        guard = self._structural_tokens.pop(fingerprint, None)
        if guard is None:
            raise StructuralResolutionRefused(
                "guarded DOM actuation token is missing, stale, or already consumed"
            )
        try:
            resolved = self._locator_with_scope(locator)
            if resolved is None:
                raise StructuralResolutionRefused(
                    "guarded DOM actuation requires an exact structural locator"
                )
            scope, loc = resolved
            if (
                scope != guard.scope
                or tuple(locator.frame_path or ()) != guard.frame_path
            ):
                raise StructuralResolutionRefused(
                    "guarded DOM frame context changed before delivery"
                )
            if not self._context_guard_is_current(guard):
                raise StructuralResolutionRefused(
                    "guarded DOM execution context changed before delivery"
                )
            box = loc.bounding_box()
            if not isinstance(box, dict) or not self._frame_chain_matches(
                scope, guard.frame_path, box
            ):
                raise StructuralResolutionRefused(
                    "guarded DOM frame chain changed before delivery"
                )
            if loc.count() != 1 or not self._guard_is_current(loc, guard.token):
                raise StructuralResolutionRefused(
                    "guarded DOM target or record identity changed before delivery"
                )
            token_locator = self._token_locator(guard.token, guard.scope)
            if token_locator.count() != 1:
                raise StructuralResolutionRefused(
                    "guarded DOM token is missing or ambiguous at delivery"
                )
            try:
                # Separate Playwright's actionability trial from the real input
                # attempt.  Trial failures are proven pre-dispatch refusals;
                # only an exception from the subsequent real click is delivery
                # uncertainty.
                if double:
                    token_locator.dblclick(timeout=1000, trial=True)
                else:
                    token_locator.click(timeout=1000, trial=True)
            except Exception as exc:
                raise StructuralResolutionRefused(
                    "guarded DOM target was unactionable during its pre-dispatch trial"
                ) from exc
            if (
                not self._context_guard_is_current(guard)
                or loc.count() != 1
                or not self._guard_is_current(loc, guard.token)
            ):
                raise StructuralResolutionRefused(
                    "guarded DOM target or context changed after the "
                    "pre-dispatch actionability trial"
                )
            # This is the last no-input boundary.  The externally supplied
            # qualification observer can cover context that the target page
            # cannot declare (for example a browser inside a managed remote
            # session), so the DOM guard alone is not sufficient.
            self._assert_qualification_environment_current()
            close_expected = self._take_page_close_expectation()
            open_before = not self._page_is_closed()
            witness = "__oaflow_witness_" + uuid.uuid4().hex
            try:
                armed = guard.scope.evaluate(
                    "([sel, key]) => { const el = document.querySelector(sel); "
                    f"if (!el) return false; ({_ARM_DISPATCH_WITNESS_JS})(el, key); "
                    "return true; }",
                    [f"[{self._token_attribute(guard.token)}]", witness],
                )
                if armed is not True:
                    raise RuntimeError("the guarded target is gone")
            except Exception as exc:
                raise StructuralResolutionRefused(
                    "could not arm the check of where the click lands"
                ) from exc
            try:
                if double:
                    token_locator.dblclick(timeout=1000)
                else:
                    token_locator.click(timeout=1000)
            except Exception as exc:
                # Every structural/context/identity check above happens before
                # this call.  Once Playwright begins its action, an exception
                # (notably frame detach/navigation) cannot prove that the
                # browser emitted no input.  Surface a typed uncertainty so the
                # runtime verifies the effect exactly once and never retries,
                # unless this page was expected to close itself on this click.
                if not (
                    _is_target_closed_error(exc)
                    and self._closed_itself_as_expected(close_expected, open_before)
                ):
                    raise ActionDeliveryUncertain(
                        operation="dom_double_click" if double else "dom_click",
                        native=False,
                        target_fingerprint=fingerprint,
                        cause_type=type(exc).__name__,
                    ) from exc
            self._check_dispatch_witness(scope, witness, fingerprint, double=double)
        except ActionDeliveryUncertain:
            raise
        except StructuralResolutionRefused:
            raise
        except Exception as exc:
            raise StructuralResolutionRefused(
                "guarded DOM target changed or became unactionable before delivery"
            ) from exc
        finally:
            self._cleanup_guard(guard.token, guard.scope)
        return ActionDeliveryReceipt(
            receipt_id=f"playwright-{uuid.uuid4().hex}",
            operation="dom_double_click" if double else "dom_click",
            native=False,
            target_fingerprint=fingerprint,
            delivered_at=datetime.now(timezone.utc).isoformat(),
        )

    def drag_structural_guarded(
        self,
        source_locator: StructuralLocator,
        source_handle: StructuralHandle,
        destination_locator: StructuralLocator,
        destination_handle: StructuralHandle,
    ) -> ActionDeliveryReceipt:
        """Drag between two exact DOM elements retained from one resolution pass."""

        source_fingerprint = source_handle.target_fingerprint
        destination_fingerprint = destination_handle.target_fingerprint
        if (
            source_fingerprint is None
            or destination_fingerprint is None
            or source_fingerprint == destination_fingerprint
        ):
            raise StructuralResolutionRefused(
                "guarded DOM drag requires two distinct target fingerprints"
            )
        source_guard = self._structural_tokens.pop(source_fingerprint, None)
        destination_guard = self._structural_tokens.pop(destination_fingerprint, None)
        if source_guard is None or destination_guard is None:
            for guard in (source_guard, destination_guard):
                if guard is not None:
                    self._cleanup_guard(guard.token, guard.scope)
            raise StructuralResolutionRefused(
                "guarded DOM drag endpoint is missing, stale, or already consumed"
            )

        def current_token_locator(
            locator: StructuralLocator,
            guard: _StructuralGuard,
        ) -> Any:
            resolved = self._locator_with_scope(locator)
            if resolved is None:
                raise StructuralResolutionRefused(
                    "guarded DOM drag endpoint no longer resolves uniquely"
                )
            scope, candidate = resolved
            if (
                scope != guard.scope
                or tuple(locator.frame_path or ()) != guard.frame_path
            ):
                raise StructuralResolutionRefused(
                    "guarded DOM drag frame context changed before delivery"
                )
            if (
                not self._context_guard_is_current(guard)
                or candidate.count() != 1
                or not self._guard_is_current(candidate, guard.token)
            ):
                raise StructuralResolutionRefused(
                    "guarded DOM drag endpoint, record, or context changed before delivery"
                )
            token_locator = self._token_locator(guard.token, guard.scope)
            if token_locator.count() != 1:
                raise StructuralResolutionRefused(
                    "guarded DOM drag token is missing or ambiguous at delivery"
                )
            return token_locator

        try:
            source = current_token_locator(source_locator, source_guard)
            destination = current_token_locator(destination_locator, destination_guard)
            try:
                source.drag_to(destination, timeout=1000, trial=True)
            except Exception as exc:
                raise StructuralResolutionRefused(
                    "guarded DOM drag endpoints were unactionable during pre-dispatch trial"
                ) from exc
            source = current_token_locator(source_locator, source_guard)
            destination = current_token_locator(destination_locator, destination_guard)
            self._assert_qualification_environment_current()
            try:
                source.drag_to(destination, timeout=1000)
            except Exception as exc:
                raise ActionDeliveryUncertain(
                    operation="guarded_dom_drag",
                    native=False,
                    target_fingerprint=source_fingerprint,
                    cause_type=type(exc).__name__,
                ) from exc
        except ActionDeliveryUncertain:
            raise
        except StructuralResolutionRefused:
            raise
        except Exception as exc:
            raise StructuralResolutionRefused(
                "guarded DOM drag endpoints changed before delivery"
            ) from exc
        finally:
            self._cleanup_guard(source_guard.token, source_guard.scope)
            self._cleanup_guard(destination_guard.token, destination_guard.scope)

        return ActionDeliveryReceipt(
            receipt_id=f"playwright-{uuid.uuid4().hex}",
            operation="guarded_dom_drag",
            native=False,
            target_fingerprint=structural_resolution_fingerprint(
                source_locator,
                source_handle,
            ),
            destination_fingerprint=structural_resolution_fingerprint(
                destination_locator,
                destination_handle,
            ),
            delivered_at=datetime.now(timezone.utc).isoformat(),
        )

    def _arm_guarded_coordinate(
        self,
        x: int,
        y: int,
        *,
        allow_editable: bool,
        submit_binding: Optional[dict[str, str]] = None,
    ) -> None:
        self.cancel_guarded_coordinate()
        point = (int(x), int(y))
        token = uuid.uuid4().hex
        scope: Any = self.page
        try:
            frame_point = self._frame_point(*point)
            if frame_point is None:
                raise StructuralResolutionRefused(
                    "visual point has no exact hit-tested DOM frame context"
                )
            scope = frame_point.scope
            observed = scope.evaluate(
                _BIND_COORDINATE_TARGET_JS,
                {
                    "storeKey": self._structural_store_key,
                    "tokenAttribute": self._token_attribute(token),
                    "token": token,
                    "x": frame_point.x,
                    "y": frame_point.y,
                    "requireRowIdentity": True,
                    "allowEditable": allow_editable,
                    "submitBinding": submit_binding,
                },
            )
            if not isinstance(observed, dict):
                raise StructuralResolutionRefused(
                    "the unlabeled control changed while its submit binding "
                    "was being leased"
                    if submit_binding is not None
                    else "visual point is not an identity-bearing actionable "
                    "DOM element"
                )
            offset = observed.get("offset")
            bound_point = observed.get("point")
            if (
                not isinstance(offset, list)
                or len(offset) != 2
                or not all(isinstance(value, (int, float)) for value in offset)
                or not isinstance(bound_point, list)
                or len(bound_point) != 2
                or not all(isinstance(value, (int, float)) for value in bound_point)
            ):
                raise StructuralResolutionRefused(
                    "visual DOM actuation could not bind the resolved point"
                )
            fingerprint = hashlib.sha256(token.encode("ascii")).hexdigest()
            self._guarded_coordinate = _CoordinateGuard(
                point=point,
                local_point=(float(bound_point[0]), float(bound_point[1])),
                fingerprint=fingerprint,
                token=token,
                offset=(float(offset[0]), float(offset[1])),
                allow_editable=allow_editable,
                scope=scope,
                frame_path=frame_point.frame_path,
            )
        except Exception:
            self._cleanup_guard(token, scope)
            raise

    def arm_guarded_coordinate(self, x: int, y: int) -> None:
        """Bind an actionable visual point before identity readback."""

        self._arm_guarded_coordinate(x, y, allow_editable=False)

    def arm_guarded_editable_coordinate(self, x: int, y: int) -> None:
        """Bind an editable field for an identity-gated focusing click."""

        self._arm_guarded_coordinate(x, y, allow_editable=True)

    # -- submit binding (openadapt_flow.backend.SubmitBindingBackend) --------

    def _observe_submit_binding(self, x: int, y: int) -> Optional[dict[str, Any]]:
        """Raw page observation (``{observation, canon}``) at a point."""

        point = self._frame_point(int(x), int(y))
        if point is None:
            return None
        raw = point.scope.evaluate(
            _SUBMIT_BINDING_AT_JS,
            {"x": point.x, "y": point.y, "fillKey": self._fill_store_key},
        )
        if not isinstance(raw, dict) or not isinstance(raw.get("canon"), str):
            return None
        return raw

    def submit_binding_at(self, x: int, y: int) -> Optional[dict[str, Any]]:
        """Observe how the control at ``(x, y)`` relates to the filled fields.

        RECORD-TIME seam. Returns the PHI-free structural observation of
        :mod:`openadapt_flow.submit_binding` (the icon geometry already
        replaced by its SHA-256), or None when no actionable control is at the
        point or the page cannot be read. Never raises.
        """

        try:
            raw = self._observe_submit_binding(x, y)
            if raw is None:
                return None
            observation = observation_from_page(raw.get("observation"))
        except Exception:
            return None
        return observation.model_dump(mode="json", exclude_none=True)

    def arm_guarded_submit_coordinate(
        self, x: int, y: int, *, binding: SubmitBinding
    ) -> None:
        """Arm a guarded click whose record tie is a verified submit binding.

        The control at the resolved point must yield an observation that
        matches ``binding`` (form ownership, submit role, position relative to
        the fields this backend typed into, icon, and uniqueness). The lease
        then holds that exact observation: delivery refuses if the element,
        the fields, or any other unlabeled control after them changes.

        Raises:
            StructuralResolutionRefused: when there is no control, the page
                cannot be read, or the live binding differs from ``binding``.
        """

        self.cancel_guarded_coordinate()
        try:
            raw = self._observe_submit_binding(x, y)
        except Exception as exc:
            raise StructuralResolutionRefused(
                "could not read the page structure to verify the submit binding"
            ) from exc
        if raw is None:
            raise StructuralResolutionRefused(
                "no actionable control at the resolved point to verify the "
                "submit binding against"
            )
        try:
            observation = observation_from_page(raw.get("observation"))
        except ValueError as exc:
            raise StructuralResolutionRefused(
                "the page returned a malformed submit-binding observation"
            ) from exc
        reason = verify_submit_binding(binding, observation)
        if reason is not None:
            raise StructuralResolutionRefused(
                "the unlabeled control at the resolved point is not bound to "
                f"the form this run filled: {reason}"
            )
        self._arm_guarded_coordinate(
            x,
            y,
            allow_editable=False,
            submit_binding={
                "fillKey": self._fill_store_key,
                "expected": str(raw["canon"]),
            },
        )

    def cancel_guarded_coordinate(self) -> None:
        """Cancel and clean the current one-shot visual DOM binding."""

        pending = self._guarded_coordinate
        self._guarded_coordinate = None
        if pending is not None:
            self._cleanup_guard(pending.token, pending.scope)

    def act_guarded_coordinate(
        self,
        x: int,
        y: int,
        *,
        expected_frame_sha256: str,
        double: bool = False,
        button: str = "left",
    ) -> ActionDeliveryReceipt:
        """Consume the target binding armed before the fresh identity read.

        The already-armed MutationObserver covers hidden mutations,
        pixel-identical node replacement, and every target/row subtree change
        from before the identity observation through Playwright's real pointer
        delivery. Unlike a remote pixel-only lease, this DOM lease deliberately
        does not require byte-identical full-viewport screenshots: caret
        painting and unrelated page animation are not target changes.
        """

        point = (int(x), int(y))
        pending = self._guarded_coordinate
        self._guarded_coordinate = None
        if pending is None:
            raise StructuralResolutionRefused(
                "visual DOM actuation has no pre-identity target binding"
            )
        if button not in {"left", "right"}:
            self._cleanup_guard(pending.token, pending.scope)
            raise StructuralResolutionRefused(
                f"unsupported guarded pointer button {button!r}"
            )
        if double and button != "left":
            self._cleanup_guard(pending.token, pending.scope)
            raise StructuralResolutionRefused(
                "guarded right-button double click is not supported"
            )
        operation = (
            "guarded_coordinate_double_click"
            if double
            else (
                "guarded_coordinate_right_click"
                if button == "right"
                else "guarded_coordinate_click"
            )
        )
        try:
            if pending.point != point:
                raise StructuralResolutionRefused(
                    "visual DOM actuation point changed after target binding"
                )
            # Retain the protocol argument for cross-backend compatibility.
            # Browser delivery is bound by the stronger target/record/context
            # lease below; remote pixel backends continue to enforce their
            # exact fresh-frame lease.
            del expected_frame_sha256
            token_locator = self._token_locator(pending.token, pending.scope)
            if not self._point_guard_is_current(
                pending,
                token_locator,
            ):
                raise StructuralResolutionRefused(
                    "visual target, frame, record, or context changed before delivery"
                )
            position = {"x": pending.offset[0], "y": pending.offset[1]}
            try:
                if double:
                    token_locator.dblclick(
                        position=position,
                        timeout=1000,
                        trial=True,
                    )
                else:
                    token_locator.click(
                        position=position,
                        timeout=1000,
                        trial=True,
                        button=button,
                    )
            except Exception as exc:
                raise StructuralResolutionRefused(
                    "identity-bound visual target was unactionable during its "
                    "pre-dispatch trial"
                ) from exc
            if not self._point_guard_is_current(
                pending,
                token_locator,
            ):
                raise StructuralResolutionRefused(
                    "visual target, frame, record, or context changed after the "
                    "pre-dispatch actionability trial"
                )
            self._assert_qualification_environment_current()
            close_expected = self._take_page_close_expectation()
            open_before = not self._page_is_closed()
            try:
                if double:
                    token_locator.dblclick(position=position, timeout=1000)
                else:
                    token_locator.click(
                        position=position,
                        timeout=1000,
                        button=button,
                    )
            except Exception as exc:
                if not (
                    _is_target_closed_error(exc)
                    and self._closed_itself_as_expected(close_expected, open_before)
                ):
                    raise ActionDeliveryUncertain(
                        operation=operation,
                        native=False,
                        target_fingerprint=pending.fingerprint,
                        cause_type=type(exc).__name__,
                    ) from exc
        except ActionDeliveryUncertain:
            raise
        except StructuralResolutionRefused:
            raise
        except Exception as exc:
            raise StructuralResolutionRefused(
                "identity-bound visual target became unactionable before delivery"
            ) from exc
        finally:
            self._cleanup_guard(pending.token, pending.scope)
        return ActionDeliveryReceipt(
            receipt_id=f"playwright-coordinate-{uuid.uuid4().hex}",
            operation=operation,
            native=False,
            target_fingerprint=pending.fingerprint,
            delivered_at=datetime.now(timezone.utc).isoformat(),
        )

    def arm_guarded_keyboard(self, x: int, y: int) -> None:
        """Lease the exact focused element/record before identity readback."""

        # KEY delivery and the post-focus TYPE phase do not consume a structural
        # click handle. Remove those now-unused observers before adding the
        # keyboard token so the guards cannot invalidate one another merely by
        # cleaning their private DOM attributes.
        self.cancel_pending_structural_guards()
        self.cancel_guarded_keyboard()
        token = uuid.uuid4().hex
        scope: Any = self.page
        try:
            point = (int(x), int(y))
            frame_point = self._frame_point(*point)
            if frame_point is None:
                raise StructuralResolutionRefused(
                    "consequential keyboard action has no exact hit-tested "
                    "DOM frame context"
                )
            scope = frame_point.scope
            observed = scope.evaluate(
                _BIND_FOCUSED_TARGET_JS,
                {
                    "storeKey": self._structural_store_key,
                    "tokenAttribute": self._token_attribute(token),
                    "token": token,
                    "x": frame_point.x,
                    "y": frame_point.y,
                    "requireRowIdentity": True,
                    "requireFocused": True,
                    "admitFormField": bool(self.keyboard_admits_form_fields),
                },
            )
            if not isinstance(observed, dict):
                raise StructuralResolutionRefused(
                    "consequential keyboard action has no focused "
                    "identity-bearing DOM target at the resolved point"
                )
            bound_point = observed.get("point")
            if (
                not isinstance(bound_point, list)
                or len(bound_point) != 2
                or not all(isinstance(value, (int, float)) for value in bound_point)
            ):
                raise StructuralResolutionRefused(
                    "focused keyboard target could not bind the resolved point"
                )
            fingerprint = hashlib.sha256(token.encode("ascii")).hexdigest()
            self._guarded_keyboard = _KeyboardGuard(
                point=point,
                local_point=(float(bound_point[0]), float(bound_point[1])),
                fingerprint=fingerprint,
                token=token,
                scope=scope,
                frame_path=frame_point.frame_path,
            )
        except Exception:
            self._cleanup_guard(token, scope)
            raise

    def cancel_guarded_keyboard(self) -> None:
        """Cancel and clean the current one-shot focused-element lease."""

        pending = self._guarded_keyboard
        self._guarded_keyboard = None
        if pending is not None:
            self._cleanup_guard(pending.token, pending.scope)

    def guarded_keyboard_frame(self) -> bytes:
        """Capture a caret-stable frame without mutating the focused field.

        ``caret="initial"`` prevents Playwright from toggling inline styles on
        the editable element inside a guarded record row. A temporary
        screenshot stylesheet hides the caret from the pixels and stops it
        blinking (``caret-animation: manual``, ignored by browsers that don't
        know it), so consecutive captures provide a stable resolver/identity
        observation; the stylesheet is injected outside the guarded row.
        Without the second rule a transparent caret still blinks, and each
        blink repaints: in Chromium consecutive frames then differ in a few
        anti-aliased pixels, so a frame digest taken by one capture didn't
        match the next one (a readiness drill's signed frame, for example).
        """

        def capture() -> bytes:
            options: dict[str, Any] = {}
            if self._screenshot_scale == "css":
                options["scale"] = "css"
            return self.page.screenshot(
                type="png",
                full_page=False,
                caret="initial",
                style=(
                    "* { caret-color: transparent !important; "
                    "caret-animation: manual !important; }"
                ),
                **options,
            )

        previous = capture()
        for _attempt in range(3):
            current = capture()
            if current == previous:
                return current
            previous = current
        # A continuously changing surface remains different from the earlier
        # preflight hash and is refused by the caller. Never coerce instability
        # into a matching frame.
        return previous

    def _act_guarded_keyboard(
        self,
        *,
        expected_frame_sha256: str,
        operation: str,
        deliver: Callable[[Any], None],
    ) -> ActionDeliveryReceipt:
        pending = self._guarded_keyboard
        self._guarded_keyboard = None
        if pending is None:
            raise StructuralResolutionRefused(
                "keyboard actuation has no pre-identity focused-element lease"
            )
        try:
            # Retain the protocol argument for cross-backend compatibility.
            # The browser's one-shot focused-element/record/context lease is
            # the authoritative race guard. Full-frame byte equality is both
            # weaker semantically and unstable around caret painting.
            del expected_frame_sha256
            token_locator = self._token_locator(pending.token, pending.scope)
            if not self._point_guard_is_current(
                pending,
                token_locator,
                require_focused=True,
            ):
                raise StructuralResolutionRefused(
                    "focused keyboard target, frame, record, or context changed "
                    "before delivery"
                )
            self._assert_qualification_environment_current()
            try:
                deliver(token_locator)
            except Exception as exc:
                raise ActionDeliveryUncertain(
                    operation=operation,
                    native=False,
                    target_fingerprint=pending.fingerprint,
                    cause_type=type(exc).__name__,
                ) from exc
        except ActionDeliveryUncertain:
            raise
        except StructuralResolutionRefused:
            raise
        except Exception as exc:
            raise StructuralResolutionRefused(
                "identity-bound keyboard target became unactionable before delivery"
            ) from exc
        finally:
            self._cleanup_guard(pending.token, pending.scope)
        return ActionDeliveryReceipt(
            receipt_id=f"playwright-keyboard-{uuid.uuid4().hex}",
            operation=operation,
            native=False,
            target_fingerprint=pending.fingerprint,
            delivered_at=datetime.now(timezone.utc).isoformat(),
        )

    def press_guarded(
        self,
        key: str,
        *,
        expected_frame_sha256: str,
    ) -> ActionDeliveryReceipt:
        """Press a key/chord through the pre-identity focused-element lease."""

        chord = _normalize_chord(key)
        return self._act_guarded_keyboard(
            expected_frame_sha256=expected_frame_sha256,
            operation="guarded_dom_key",
            deliver=lambda locator: locator.press(chord, timeout=1000),
        )

    def type_text_guarded(
        self,
        text: str,
        *,
        expected_frame_sha256: str,
    ) -> ActionDeliveryReceipt:
        """Type through the pre-identity focused-element lease."""

        self._register_focused_field()
        receipt = self._act_guarded_keyboard(
            expected_frame_sha256=expected_frame_sha256,
            operation="guarded_dom_type",
            # Keys go through the leased element itself, never the page
            # keyboard, so delivery stays bound to the checked target.
            deliver=lambda locator: (
                (
                    _is_iso_date(text)
                    and _fill_iso_date(locator.element_handle(timeout=1000), text)
                )
                or locator.press_sequentially(text, timeout=1000)
            ),
        )
        self._snapshot_focused_field(text)
        return receipt

    def _handle_screenshot_frame_lifecycle(self, _frame: Any = None) -> None:
        """Advance the irreversible frame-tree generation."""

        self._screenshot_frame_generation += 1

    def stop_screenshot_mask_tracking(self) -> None:
        """Remove recording-only frame listeners from an external page."""

        if not self._screenshot_frame_tracking:
            return
        for event in ("frameattached", "framedetached", "framenavigated"):
            try:
                self.page.remove_listener(event, self._screenshot_frame_listener)
            except Exception:
                pass
        self._screenshot_frame_tracking = False

    @staticmethod
    def _same_frames(left: tuple[Any, ...], right: tuple[Any, ...]) -> bool:
        return len(left) == len(right) and all(
            before is after for before, after in zip(left, right)
        )

    def focused_select_label_at(self, x: int, y: int) -> Optional[str]:
        """Selected option label of the FOCUSED ``<select>`` under ``(x, y)``.

        ``None`` unless the hit-tested element at the point (through the real
        frame chain) is a select that also holds focus. Used to verify typed
        input into a dropdown without OCR; never raises.
        """
        try:
            point = self._frame_point(int(x), int(y))
            if point is None:
                return None
            out = point.scope.evaluate(_FOCUSED_SELECT_AT_JS, [point.x, point.y])
        except Exception:
            return None
        return out if isinstance(out, str) else None

    def page_change_marker(self) -> Optional[str]:
        """Marker of the last change seen by the latest quiet probe, or None.

        Two quiet probes with the same marker prove nothing in the page (DOM,
        events, network, frames) changed between them.
        """
        tracker = getattr(self, "_quiescence", None)
        return getattr(tracker, "marker", None) if tracker is not None else None

    def post_save_view(self) -> Optional[dict[str, Any]]:
        """What a person sees on the page, for the post-save screen check.

        In memory only (the caller keeps counts, never this text). Only text
        that is rendered, opaque and inside the viewport counts. Keys:

        - ``records``: field observations outside banners, toasts and status
          messages (``role`` alert/status/log, ``aria-live``, or an id or class
          naming a banner, toast, alert, notice, flash or snackbar): one
          ``line`` per line of a block's text, one ``row`` per table row
          (``[header, cell]`` pairs, column spans respected) and one ``dl``
          per definition list;
        - ``status_texts``: text of those status regions;
        - ``error_texts``: text of visible error regions (``role=alert``, or an
          id or class naming an error);
        - ``invalid_controls``: how many visible controls are ``aria-invalid``;
        - ``editables``: visible editable controls, each with a stable
          ``key`` (its element path), its current ``value`` and ``rich`` for
          editable content.

        None when a frame that is shown can't be read: a frame the check
        can't see might hold the error or the still-open form.
        """
        try:
            return self._view_of(self.page)
        except Exception:  # noqa: BLE001 - evidence only
            return None

    def _view_of(self, page: Any) -> Optional[dict[str, Any]]:
        """:meth:`post_save_view` of ``page``."""
        try:
            frames = [f for f in page.frames if not f.is_detached()]
        except Exception:
            return None
        main = page.main_frame
        merged: dict[str, Any] = {
            "records": [],
            "status_texts": [],
            "error_texts": [],
            "invalid_controls": 0,
            "editables": [],
        }
        for frame in frames:
            if frame is not main:
                try:
                    shown = frame.frame_element().evaluate(
                        "e => { const r = e.getBoundingClientRect();"
                        " return e.checkVisibility({checkOpacity: true,"
                        " checkVisibilityCSS: true}) && r.width > 0 && r.height > 0"
                        " && r.bottom > 0 && r.right > 0 && r.top < innerHeight"
                        " && r.left < innerWidth; }"
                    )
                except Exception:
                    return None
                if not shown:
                    continue  # a hidden frame shows a person nothing
            try:
                view = frame.evaluate(_POST_SAVE_VIEW_JS)
            except Exception:
                return None
            if not isinstance(view, dict):
                return None
            for key in ("records", "status_texts", "error_texts"):
                value = view.get(key)
                if isinstance(value, list):
                    merged[key].extend(value)
            for item in view.get("editables") or ():
                if isinstance(item, dict):
                    where = "main" if frame is main else f"{frame.name}|{frame.url}"
                    merged["editables"].append(
                        {**item, "key": f"{where}:{item.get('key')}"}
                    )
            count = view.get("invalid_controls")
            if isinstance(count, int) and not isinstance(count, bool):
                merged["invalid_controls"] += count
        return merged

    def document_marker(self) -> Optional[dict[str, Any]]:
        """Which document the page shows: ``{"origin": <time origin>, "url"}``.

        Two markers with the same ``origin`` are the same document: the page
        was not loaded again in between (a single-page app only changed its
        route). None when the page can't be read.
        """
        try:
            marker = self.page.evaluate(
                "() => ({origin: performance.timeOrigin, url: location.href})"
            )
        except Exception:  # noqa: BLE001 - evidence only
            return None
        return marker if isinstance(marker, dict) else None

    def reopen_view(self, timeout_s: float = 10.0) -> Optional[dict[str, Any]]:
        """Reopen the page the save left, the way a person would, and read it.

        Loads the current URL in a new tab of the same browser session (a
        fresh GET page load that bypasses the cache) and returns its
        :meth:`post_save_view`; the acting tab is left as it is. The caller
        decides whether reloading this URL is safe. None when the page can't
        be opened or read.
        """
        try:
            url = self.page.url
            context = self.page.context
        except Exception:  # noqa: BLE001 - evidence only
            return None
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return None
        page = None
        try:
            page = context.new_page()
            page.set_extra_http_headers(
                {"Cache-Control": "no-cache", "Pragma": "no-cache"}
            )
            page.set_viewport_size(
                self.page.viewport_size or {"width": 1280, "height": 800}
            )
            page.goto(url, wait_until="load", timeout=timeout_s * 1000)
            try:
                page.wait_for_load_state("networkidle", timeout=timeout_s * 1000)
            except Exception:  # noqa: BLE001 - a page that never idles is read as is
                pass
            page.wait_for_timeout(250)
            return self._view_of(page)
        except Exception:  # noqa: BLE001 - evidence only
            return None
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:  # noqa: BLE001
                    pass

    def visible_text_present(self, text: str) -> Optional[bool]:
        """Is ``text`` rendered visibly in the viewport, per the DOM?

        Returns ``True`` only when some element's rendered text (``innerText``)
        contains ``text`` as an exact case-insensitive substring once
        everything but letters and digits is removed (recorded OCR texts often
        lose spaces and misread punctuation; the OCR tier itself accepts an
        80% contiguous match, so this is still the stricter check), and
        that element is not hidden or transparent, intersects its document's
        viewport, AND a hit test through the real frame chain at that point
        lands on it (so text under a dialog, clipped by its frame, or scrolled
        out of view does not count). Otherwise ``None``: the DOM could not
        prove presence, and the caller must fall back to its visual check. It
        never answers ``False``; a DOM miss is not evidence of absence (text
        can be painted by canvas or images). Never raises.
        """
        if not isinstance(text, str) or not text.strip():
            return None
        try:
            frames = [f for f in self.page.frames if not f.is_detached()]
        except Exception:
            return None
        main = self.page.main_frame
        for frame in frames:
            try:
                candidates = frame.evaluate(_VISIBLE_TEXT_CANDIDATES_JS, text)
            except Exception:
                continue
            if not candidates:
                continue
            offset = (0.0, 0.0)
            if frame is not main:
                try:
                    handle = frame.frame_element()
                    box = handle.bounding_box()
                    inner = handle.evaluate(
                        "el => [el.clientLeft + parseFloat(getComputedStyle(el)"
                        ".paddingLeft || 0), el.clientTop + parseFloat("
                        "getComputedStyle(el).paddingTop || 0)]"
                    )
                except Exception:
                    continue
                if not box:
                    continue
                offset = (box["x"] + float(inner[0]), box["y"] + float(inner[1]))
            for cx, cy in candidates:
                x = int(round(cx + offset[0]))
                y = int(round(cy + offset[1]))
                try:
                    point = self._frame_point(x, y)
                except Exception:
                    point = None
                if point is None:
                    continue
                scope_frame = main if point.scope is self.page else point.scope
                if scope_frame != frame:
                    continue
                try:
                    if point.scope.evaluate(
                        _TEXT_AT_POINT_JS, [point.x, point.y, text]
                    ):
                        return True
                except Exception:
                    continue
        return None

    def page_quiescent(self, window_s: float) -> Optional[bool]:
        """Has the page been quiet (DOM, events, animations, network) for
        ``window_s``, with the result rendered?

        ``True`` only when every frame and the network were quiet for the whole
        window with at least two frames rendered since the last change; ``False``
        while anything is still changing; ``None`` when the page cannot be
        judged from page signals (visible canvas/video, evaluation failure),
        in which case the caller must use the screenshot settle. Never raises.
        """
        tracker = getattr(self, "_quiescence", None)
        if tracker is None:
            return None
        return tracker.probe(window_s)

    def page_quiet_retry_after(self) -> float:
        """After a busy :meth:`page_quiescent`, the seconds before which no
        probe can answer quiet; 0.0 when unknown. A wait hint only: the next
        probe still judges every signal."""
        tracker = getattr(self, "_quiescence", None)
        value = getattr(tracker, "retry_after_s", 0.0) if tracker is not None else 0.0
        return float(value) if isinstance(value, (int, float)) else 0.0

    def _capture_across_navigation(self, options: dict[str, Any]) -> bytes:
        """Capture the viewport, retrying only failures caused by a navigation.

        The screenshot guard runs before every attempt, so a retry can never
        capture a page the guard would refuse. Any other error, or a
        transient one that persists past the deadline, propagates.
        """
        deadline = time.monotonic() + _NAVIGATION_SCREENSHOT_TIMEOUT_S
        while True:
            if self._screenshot_guard is not None:
                self._screenshot_guard()
            try:
                return self.page.screenshot(
                    type="png",
                    full_page=False,
                    timeout=_NAVIGATION_SCREENSHOT_ATTEMPT_TIMEOUT_MS,
                    **options,
                )
            except Exception as error:
                message = str(error)
                if (
                    not any(m in message for m in _TRANSIENT_SCREENSHOT_ERRORS)
                    or time.monotonic() >= deadline
                ):
                    raise
            try:
                self.page.wait_for_load_state(
                    "load", timeout=_NAVIGATION_SCREENSHOT_ATTEMPT_TIMEOUT_MS
                )
            except Exception:
                pass
            time.sleep(_MASKED_SCREENSHOT_RETRY_SLEEP_S)

    @timed_span("screenshot")
    def screenshot(self) -> bytes:
        """Return a stable current full-viewport frame as PNG bytes."""
        if self._closed_page_frame and self._page_is_closed():
            return self._closed_frame()
        try:
            if self._bring_to_front_before_capture:
                # A no-op for the tab already in front.
                self.page.bring_to_front()
            png = self._live_screenshot()
        except Exception:
            # The page closed itself while the frame was being captured.
            if self._closed_page_frame and self._page_is_closed():
                return self._closed_frame()
            raise
        if self._closed_page_frame:
            try:
                from openadapt_flow.runtime.resolver import png_size

                self._last_frame_size = png_size(png)
            except Exception:
                pass
        return png

    # -- JavaScript dialogs -------------------------------------------------

    def arm_dialog(
        self,
        response: str,
        message: Optional[str],
        message_pattern: Optional[str] = None,
        kind: Optional[str] = None,
    ) -> None:
        """Answer the next dialog with ``response`` if it shows ``message``.

        ``message_pattern`` (a full-match regex) replaces ``message`` when
        given. With neither (recording) any dialog is answered and its text
        reported. A dialog whose text does not match is DISMISSED, never
        accepted, and reported as a mismatch. Every dialog this page shows
        while the listener exists is answered and reported, so an unexpected
        one can never be accepted by default.
        """

        if response not in ("accept", "dismiss"):
            raise ValueError("a dialog response is 'accept' or 'dismiss'")
        if kind not in (None, "alert", "confirm", "prompt", "beforeunload"):
            raise ValueError("unsupported dialog kind")
        self.watch_dialogs()
        pattern = (
            re.compile(message_pattern, re.DOTALL)
            if message_pattern is not None
            else None
        )
        self._dialog_armed = (
            response,
            message,
            pattern,
            kind,
            self._dialog_document_generation,
        )
        self._dialogs_seen = []

    def watch_dialogs(self) -> None:
        """Answer every dialog from now on, so none is dismissed unseen.

        Called once by the runtime before a run. A dialog no step armed is
        dismissed and kept for :meth:`take_unexpected_dialogs`; the runtime
        stops the run on it instead of carrying on after Playwright's silent
        default dismissal changed what the page did.
        """

        if not self._dialog_listening:
            self.page.on("dialog", self._on_dialog)
            for event in ("frameattached", "framedetached", "framenavigated"):
                self.page.on(event, self._dialog_document_changed)
            self._dialog_listening = True

    def _dialog_document_changed(self, _frame: Any) -> None:
        self._dialog_document_generation += 1

    def dialog_scope_error(self) -> Optional[str]:
        """Native Dialog events expose a page, not their producer document.

        A recorded kind is a new scoped contract. One unchanged document is
        the conservative observable scope; iframe trees cannot be attributed.
        """
        try:
            frames = self.page.frames
            if len(frames) == 1 and frames[0] == self.page.main_frame:
                return None
        except Exception:
            pass
        return "browser dialog producer document is ambiguous"

    def take_unexpected_dialogs(self) -> list[dict[str, Any]]:
        """The dialogs shown while no step had armed an answer, then clear."""

        if self._dialog_armed is not None:
            return []
        seen, self._dialogs_seen = self._dialogs_seen, []
        return seen

    # -- dropdown choices (docs/CHOICES.md) ---------------------------------

    def choose_option(
        self, contract: Any, wanted: str, *, point: tuple[int, int]
    ) -> dict[str, Any]:
        """Choose ``wanted`` in the dropdown at ``point`` (OptionChoice)."""

        from openadapt_flow.backends.choice import BrowserChoice

        if self._choice is None:
            self._choice = BrowserChoice(self.page, self._frame_point)
        self._assert_qualification_environment_current()
        return self._choice.choose(contract, wanted, point)

    def confirm_choice(self) -> bool:
        """Whether the last chosen option still shows on its control."""

        return self._choice is not None and self._choice.confirm()

    def take_dialogs(self, timeout_s: float = 0.0) -> list[dict[str, Any]]:
        """The dialogs answered since the last arm, then disarm.

        Waits up to ``timeout_s`` for the first one (a dialog can open a
        moment after the input edge). Playwright delivers the dialog event
        only while its loop runs, so the wait runs on the page.
        """

        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while not self._dialogs_seen and time.monotonic() < deadline:
            if self._page_is_closed():
                break
            try:
                self.page.wait_for_timeout(50)
            except Exception:
                break
        seen, self._dialogs_seen = self._dialogs_seen, []
        self._dialog_armed = None
        return seen

    def _on_dialog(self, dialog: Any) -> None:
        try:
            message = str(dialog.message)
        except Exception:
            message = ""
        try:
            kind = str(dialog.type)
        except Exception:
            kind = ""
        armed, self._dialog_armed = self._dialog_armed, None
        matched = False
        if armed is not None:
            _response, expected, pattern, expected_kind, generation = armed
            if pattern is not None:
                matched = pattern.fullmatch(message) is not None
            else:
                matched = expected is None or expected == message
            matched = matched and (expected_kind is None or expected_kind == kind)
            if expected_kind is not None:
                try:
                    same_page = dialog.page == self.page
                except Exception:
                    same_page = False
                matched = (
                    matched
                    and same_page
                    and generation == self._dialog_document_generation
                    and self.dialog_scope_error() is None
                )
        response = armed[0] if armed is not None and matched else "dismiss"
        self._dialogs_seen.append(
            {
                "message": message,
                "type": kind,
                "response": response,
                "matched": matched,
            }
        )
        try:
            if response == "accept":
                dialog.accept()
            else:
                dialog.dismiss()
        except Exception:
            pass

    def _page_is_closed(self) -> bool:
        try:
            return bool(self.page.is_closed())
        except Exception:
            return True

    def _closed_frame(self) -> bytes:
        """An all-black frame: what a closed popup or tab shows."""

        from io import BytesIO

        from PIL import Image

        size = self._last_frame_size
        if size is None:
            try:
                viewport = self.page.viewport_size or {}
                size = (int(viewport["width"]), int(viewport["height"]))
            except Exception:
                size = (1280, 800)
        buffer = BytesIO()
        Image.new("RGB", size, (0, 0, 0)).save(buffer, format="PNG")
        return buffer.getvalue()

    def _live_screenshot(self) -> bytes:
        base_options: dict[str, Any] = {}
        if self._screenshot_scale == "css":
            base_options["scale"] = "css"
        if not self._screenshot_mask_selectors:
            return self._capture_across_navigation(base_options)

        deadline = time.monotonic() + _MASKED_SCREENSHOT_TIMEOUT_S
        # A person answering a browser dialog in a headed recording gets this
        # long before the capture gives up.
        dialog_deadline = time.monotonic() + _DIALOG_CAPTURE_WAIT_S
        while True:
            # A retry can observe a different secret boundary even after the
            # frame tree settles. Rebind or refuse before every capture.
            if self._screenshot_guard is not None:
                self._screenshot_guard()
            generation = self._screenshot_frame_generation
            frames = tuple(self.page.frames)
            if generation != self._screenshot_frame_generation:
                if time.monotonic() >= deadline:
                    break
                time.sleep(_MASKED_SCREENSHOT_RETRY_SLEEP_S)
                continue
            options = dict(base_options)
            options["mask"] = [
                frame.locator(selector)
                for frame in frames
                for selector in self._screenshot_mask_selectors
            ]
            options["mask_color"] = "#000000"
            try:
                png = self.page.screenshot(type="png", full_page=False, **options)
                # Flush lifecycle events that Chromium sent with or before the
                # screenshot response before accepting the in-memory bytes.
                self.page.evaluate("() => null")
            except Exception as error:
                # A navigation or a dialog during the capture is retried like
                # a changed frame tree.
                if "JavaScript dialog" in str(error):
                    if time.monotonic() >= dialog_deadline:
                        raise
                    deadline = max(deadline, time.monotonic() + 1.0)
                    time.sleep(_MASKED_SCREENSHOT_RETRY_SLEEP_S)
                    continue
                if generation != self._screenshot_frame_generation or any(
                    marker in str(error) for marker in _NAVIGATION_CAPTURE_ERRORS
                ):
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(_MASKED_SCREENSHOT_RETRY_SLEEP_S)
                    continue
                raise
            # A closed root can appear during capture without changing the
            # frame tree. Its privacy refusal must escape the retry handler.
            if self._screenshot_guard is not None:
                self._screenshot_guard()
            current_frames = tuple(self.page.frames)
            if generation == self._screenshot_frame_generation and self._same_frames(
                frames, current_frames
            ):
                return png
            # ``png`` is intentionally discarded here. It never reaches the
            # recorder, disk, or a compiled bundle.
            if time.monotonic() >= deadline:
                break
            time.sleep(_MASKED_SCREENSHOT_RETRY_SLEEP_S)
        raise ScreenshotMaskStabilityError(
            "the browser frame tree changed during every secret-masked "
            "screenshot attempt; recording was refused"
        )

    def click(self, x: int, y: int, *, double: bool = False) -> None:
        """Click (or double-click) at pixel coordinates via the mouse.

        A click that closes its own page surface completes normally when that
        close was expected (:meth:`expect_page_close`). An unexpected report
        that the page closed during the click raises
        :class:`~openadapt_flow.backend.ActionDeliveryUncertain`.
        """
        self._assert_qualification_environment_current()
        expected = self._take_page_close_expectation()
        open_before = not self._page_is_closed()
        try:
            if double:
                self.page.mouse.dblclick(x, y)
            else:
                self.page.mouse.click(x, y)
        except Exception as exc:
            if not _is_target_closed_error(exc):
                raise
            if self._closed_itself_as_expected(expected, open_before):
                return
            raise ActionDeliveryUncertain(
                operation="coordinate_double_click" if double else "coordinate_click",
                native=False,
                cause_type=type(exc).__name__,
            ) from exc

    # -- a click that closes its own popup ---------------------------------

    def expect_page_close(self) -> None:
        """Expect the next click on this page to close it (one-shot).

        Only a page surface (``closed_page_frame=True``: a popup or tab a step
        opened) honours it. On the primary page a close during a click stays
        an uncertain delivery.
        """
        self._page_close_expected = True

    def cancel_page_close(self) -> None:
        """Drop an expectation no click consumed."""
        self._page_close_expected = False

    def page_closed(self) -> bool:
        """Whether this page has closed."""
        return self._page_is_closed()

    def _take_page_close_expectation(self) -> bool:
        expected, self._page_close_expected = self._page_close_expected, False
        return expected and self._closed_page_frame

    def _closed_itself_as_expected(self, expected: bool, open_before: bool) -> bool:
        """Whether a click that raised "page closed" was delivered.

        It was when the step expected its page to close, the page was open
        when the click started, and the page is confirmed closed now. The
        browser reports the close only after the page began handling input,
        and an open page cannot close itself without running its own script.
        """
        if not (expected and open_before):
            return False
        deadline = time.monotonic() + _PAGE_CLOSE_CONFIRM_S
        while True:
            if self._page_is_closed():
                return True
            if time.monotonic() >= deadline:
                return False
            try:
                # The sync API applies the page's close event only while it
                # is inside a call; a short wait lets it arrive.
                self.page.wait_for_timeout(20)
            except Exception:
                time.sleep(0.02)

    def right_click(self, x: int, y: int) -> None:
        """Open the context menu at a resolved point."""

        self._assert_qualification_environment_current()
        try:
            self.page.mouse.click(x, y, button="right")
        except Exception as exc:
            raise ActionDeliveryUncertain(
                operation="coordinate_right_click",
                native=False,
                cause_type=type(exc).__name__,
            ) from exc

    def hover(self, x: int, y: int) -> None:
        """Rest the mouse on pixel coordinates without pressing a button."""

        self._assert_qualification_environment_current()
        self.page.mouse.move(x, y)

    def drag(self, x: int, y: int, end_x: int, end_y: int) -> None:
        """Drag between two independently resolved points."""

        self._assert_qualification_environment_current()
        self.page.mouse.move(x, y)
        down_attempted = False
        try:
            self._assert_qualification_environment_current()
            down_attempted = True
            self.page.mouse.down(button="left")
            self.page.mouse.move(end_x, end_y)
        except Exception as exc:
            raise ActionDeliveryUncertain(
                operation="coordinate_drag",
                native=False,
                cause_type=type(exc).__name__,
            ) from exc
        finally:
            if down_attempted:
                try:
                    self.page.mouse.up(button="left")
                except Exception as exc:
                    raise ActionDeliveryUncertain(
                        operation="coordinate_drag",
                        native=False,
                        cause_type=type(exc).__name__,
                    ) from exc

    def drag_guarded(
        self,
        x: int,
        y: int,
        end_x: int,
        end_y: int,
        *,
        expected_frame_sha256: str,
    ) -> ActionDeliveryReceipt:
        """Bind a fresh source lease and exact-frame destination to one drag."""

        point = (int(x), int(y))
        pending = self._guarded_coordinate
        self._guarded_coordinate = None
        if pending is None:
            raise StructuralResolutionRefused(
                "visual DOM drag has no pre-identity source binding"
            )
        try:
            if pending.point != point:
                raise StructuralResolutionRefused(
                    "visual DOM drag source changed after target binding"
                )
            token_locator = self._token_locator(pending.token, pending.scope)
            if not self._point_guard_is_current(pending, token_locator):
                raise StructuralResolutionRefused(
                    "visual drag source, record, or context changed before delivery"
                )
            current_sha256 = hashlib.sha256(self.screenshot()).hexdigest()
            if not hmac.compare_digest(current_sha256, expected_frame_sha256):
                raise StructuralResolutionRefused(
                    "visual drag frame changed after both endpoints were resolved"
                )
            down_attempted = False
            try:
                self.page.mouse.move(*point)
                self._assert_qualification_environment_current()
                down_attempted = True
                self.page.mouse.down(button="left")
                self.page.mouse.move(int(end_x), int(end_y))
            except Exception as exc:
                if down_attempted:
                    raise ActionDeliveryUncertain(
                        operation="guarded_coordinate_drag",
                        native=False,
                        target_fingerprint=pending.fingerprint,
                        cause_type=type(exc).__name__,
                    ) from exc
                raise StructuralResolutionRefused(
                    "identity-bound drag became unactionable before delivery"
                ) from exc
            finally:
                if down_attempted:
                    try:
                        self.page.mouse.up(button="left")
                    except Exception as exc:
                        raise ActionDeliveryUncertain(
                            operation="guarded_coordinate_drag",
                            native=False,
                            target_fingerprint=pending.fingerprint,
                            cause_type=type(exc).__name__,
                        ) from exc
        finally:
            self._cleanup_guard(pending.token, pending.scope)
        return ActionDeliveryReceipt(
            receipt_id=f"playwright-coordinate-{uuid.uuid4().hex}",
            operation="guarded_coordinate_drag",
            native=False,
            target_fingerprint=visual_resolution_point_fingerprint(
                expected_frame_sha256,
                point,
            ),
            destination_fingerprint=visual_resolution_point_fingerprint(
                expected_frame_sha256,
                (int(end_x), int(end_y)),
            ),
            delivered_at=datetime.now(timezone.utc).isoformat(),
        )

    def _focused_plain_text_field(self) -> bool:
        try:
            return self.page.evaluate(_FOCUSED_PLAIN_TEXT_JS) is True
        except Exception:
            return False

    def _focused_element_handle(self) -> Any:
        """The focused element's handle, through frames and open shadow
        roots, or None."""

        scope: Any = self.page
        for _depth in range(9):
            handle = scope.evaluate_handle(_ACTIVE_ELEMENT_JS).as_element()
            if handle is None:
                return None
            if handle.evaluate("e => e.localName") not in {"iframe", "frame"}:
                return handle
            scope = handle.content_frame()
            if scope is None:
                return None
        return None

    def _fill_focused_iso_date(self, text: str) -> bool:
        if not _is_iso_date(text):
            return False
        try:
            target = self._focused_element_handle()
        except Exception:  # noqa: BLE001 - unreadable focus: type as before
            return False
        return target is not None and _fill_iso_date(target, text)

    def _deliver_text(self, text: str, per_key: Callable[[], None]) -> None:
        """Insert ``text`` at the caret in one call when the focused element
        is an ordinary text field (native fill: the field's ``input`` event
        fires, and ``change`` on blur, as for typing); otherwise ``per_key``
        types it key by key. An ISO date into a native date input is set
        with ``fill`` (see :func:`_fill_iso_date`)."""
        if self._fill_focused_iso_date(text):
            return
        if self.native_fill and text and self._focused_plain_text_field():
            self.page.keyboard.insert_text(text)
            return
        per_key()

    def type_text(self, text: str) -> None:
        """Type text into the currently focused element."""
        self._assert_qualification_environment_current()
        self._register_focused_field()
        self._deliver_text(text, lambda: self.page.keyboard.type(text))
        self._snapshot_focused_field(text)

    def press(self, key: str) -> None:
        """Press a key or chord, e.g. ``'Enter'`` or ``'Meta+a'``."""
        self._assert_qualification_environment_current()
        self.page.keyboard.press(_normalize_chord(key))

    def scroll(self, dx: int, dy: int) -> None:
        """Dispatch a wheel gesture at the current mouse position.

        The wheel event targets whatever element is under the pointer, so
        scrolling works inside iframes and nested scroll containers exactly
        as it does for a human — position the pointer first (a preceding
        click does this naturally during both record and replay).
        """
        self._assert_qualification_environment_current()
        self.page.mouse.wheel(dx, dy)

    @classmethod
    def launch(
        cls,
        url: str,
        headless: bool = True,
        *,
        record_video_dir: Optional[str] = None,
        before_goto: Optional[Callable[[Any], None]] = None,
    ) -> tuple["PlaywrightBackend", Callable[[], None]]:
        """Start Playwright + chromium, open ``url``, and return a backend.

        Args:
            url: URL to navigate the new page to.
            headless: Whether to launch chromium headless.
            record_video_dir: OPT-IN. When set, the page is created inside a
                browser context that records a WebM video of the session into
                this directory (one file per page, Playwright-named). ``None``
                (default) records nothing. Each launch owns a fresh context
                and page, including when it shares a browser process. The
                finished video is only flushed to disk after ``close()`` (which
                closes the context); read its path from ``backend.page.video``.
            before_goto: Called with the new page before it opens ``url``, so
                a request filter (a teach scope's egress guard) sees the first
                load too.
        Returns:
            ``(backend, close)`` where ``close()`` shuts down the browser and
            the Playwright driver (flushing the video first, when recording).
        """
        shared = _SHARED_BROWSER.get(headless)
        if shared is not None:
            pw, browser = shared
        else:
            pw, browser = _start_browser(headless)
        from openadapt_flow.backends._owned import close_owned

        context = None
        closed = False
        close_error: Optional[BaseException] = None

        def close() -> None:
            nonlocal closed, close_error
            if closed:
                if close_error is not None:
                    raise close_error
                return
            closed = True
            callbacks: list[Callable[[], None]] = []
            if context is not None:
                callbacks.append(context.close)
            if shared is None:
                callbacks.extend((browser.close, pw.stop))
            try:
                close_owned(callbacks)
            except BaseException as error:
                close_error = error
                raise

        try:
            viewport = {"width": VIEWPORT[0], "height": VIEWPORT[1]}
            options: dict[str, Any] = {
                "viewport": viewport,
                "device_scale_factor": 1,
                "service_workers": "block",
            }
            if record_video_dir is not None:
                options.update(
                    record_video_dir=record_video_dir, record_video_size=viewport
                )
            # Acquire the context explicitly, so page-acquisition failures
            # can close this invocation without closing a shared browser.
            context = browser.new_context(**options)
            page = context.new_page()
            if before_goto is not None:
                before_goto(page)
            # Install request and WebSocket guards before the first load.
            ws_guard = prepare_ws_guard(page)
            page.goto(url)
            backend = cls(page, ws_guard=ws_guard)
            backend.headless = headless
        except BaseException as error:
            close_owned((close,), primary=error)
            raise

        return backend, close


from openadapt_flow.backends._browser_process import (  # noqa: E402
    _SHARED_BROWSER,
    _start_browser,
    shared_browser,  # noqa: F401 - re-exported
)

# The page-side guard, run (``_ws_guard_call``) at the start of every
# document by an init script, and in every open frame when a save is held.
# It wraps the page's WebSocket, WebTransport, RTCPeerConnection, Worker and
# SharedWorker constructors so one constructed while the document is held is
# refused there and never created, and it drops what is sent on a WebSocket
# or RTCDataChannel while held. No ``prototype.constructor`` on a wrapped
# chain leads back to the unwrapped constructor, and the wrapper's own
# prototype is EventTarget.
#
# Nothing the page can reach can end a hold or answer for the guard, even a
# page that sees every call the backend makes (Playwright evaluates through
# the page's own ``eval``):
#
# * Its state lives in a closure; it is strict mode code (no ``.arguments``
#   or ``.caller``); calls take only string arguments, and while it runs it
#   touches only what it captured when it installed, typed arrays and
#   operators. The page sees one non-writable, non-configurable function
#   under ``key``; if ``key`` is already defined when it would install, it
#   installs nothing (-1), so holding refuses.
# * A hold comes with the SHA-256 of a secret, and only that secret ends it;
#   Python sends the secret only to end the hold.
# * A hold taken again under a different commitment answers -1.
# * Every answer is signed (SHA-256 over a secret, the call's nonce, the
#   document's name, the operation, the hold's commitment and the result)
#   with the secret the guard was installed with and never receives again:
#   the init script's for a document guarded from its start, another for
#   one guarded late. An answer Python can't verify (a commitment the page
#   swapped in included), or one that names a document twice in a pass
#   (passed on from another document's guard), stops all holds on that
#   browser.
#
# An answer is ``[sockets, workers, sends, early, document, on, signature]``
# for the hold, or -1 when the guard can't be kept here.
_WS_GUARD_JS = r"""(key, secret, start, op, x, extra, nonce) => {
  'use strict';  // no function here exposes .arguments or .caller
  const g = globalThis;
  if (key in g) {
    if (start) return -1;  // defined before the guard: never trust it
    const control = g[key];
    if (typeof control !== 'function') return -1;
    try { return control(op, x, extra, nonce); } catch (e) { return -1; }
  }
  // Only the start of a document or Python's own call installs a guard.
  if (typeof secret !== 'string') return -1;
  // Captured now: later page changes to these don't reach the guard.
  const construct = Reflect.construct, apply = Reflect.apply;
  const U8 = Uint8Array, U32 = Uint32Array, I32 = Int32Array;
  const code = String.prototype.charCodeAt;
  const HEX = '0123456789abcdef';
  const K = new U32([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1,
    0x923f82a4, 0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3,
    0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786,
    0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147,
    0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
    0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
    0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a,
    0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208,
    0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2]);
  const IV = new U32([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
  // SHA-256 of an ASCII string, as hex: typed arrays and operators only, so
  // nothing the page can change runs while it hashes.
  const sha = (str) => {
    const len = str.length, total = ((len + 9 + 63) >>> 6) << 6;
    const m = new U8(total), h = new U32(8), w = new U32(64);
    for (let i = 0; i < len; i++) m[i] = apply(code, str, [i]) & 0xff;
    m[len] = 0x80;
    const bits = len * 8;
    m[total - 4] = (bits >>> 24) & 0xff; m[total - 3] = (bits >>> 16) & 0xff;
    m[total - 2] = (bits >>> 8) & 0xff; m[total - 1] = bits & 0xff;
    for (let i = 0; i < 8; i++) h[i] = IV[i];
    for (let off = 0; off < total; off += 64) {
      for (let i = 0; i < 16; i++) {
        const j = off + 4 * i;
        w[i] = (m[j] << 24) | (m[j + 1] << 16) | (m[j + 2] << 8) | m[j + 3];
      }
      for (let i = 16; i < 64; i++) {
        const a = w[i - 15], b = w[i - 2];
        const s0 = ((a >>> 7) | (a << 25)) ^ ((a >>> 18) | (a << 14)) ^ (a >>> 3);
        const s1 = ((b >>> 17) | (b << 15)) ^ ((b >>> 19) | (b << 13)) ^
          (b >>> 10);
        w[i] = (w[i - 16] + s0 + w[i - 7] + s1) | 0;
      }
      let a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], f = h[5],
        q = h[6], r = h[7];
      for (let i = 0; i < 64; i++) {
        const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^
          ((e >>> 25) | (e << 7));
        const t1 = (r + S1 + ((e & f) ^ (~e & q)) + K[i] + w[i]) | 0;
        const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^
          ((a >>> 22) | (a << 10));
        const t2 = (S0 + ((a & b) ^ (a & c) ^ (b & c))) | 0;
        r = q; q = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a;
        a = (t1 + t2) | 0;
      }
      h[0] = (h[0] + a) | 0; h[1] = (h[1] + b) | 0; h[2] = (h[2] + c) | 0;
      h[3] = (h[3] + d) | 0; h[4] = (h[4] + e) | 0; h[5] = (h[5] + f) | 0;
      h[6] = (h[6] + q) | 0; h[7] = (h[7] + r) | 0;
    }
    let out = '';
    for (let i = 0; i < 8; i++) {
      for (let j = 28; j >= 0; j -= 4) out += HEX[(h[i] >>> j) & 15];
    }
    return out;
  };
  const define = Object.defineProperty, own = Object.getOwnPropertyNames;
  const describe = Object.getOwnPropertyDescriptor;
  const protoOf = Object.getPrototypeOf, setProto = Object.setPrototypeOf;
  const hasOwn = Object.prototype.hasOwnProperty;
  const DOMEx = g.DOMException, TypeErr = TypeError;
  const early = start === true;
  // Names this document in answers: an answer passed on from another
  // document's guard shows that document's name a second time.
  const doc = String(Math.random()).slice(2) + String(Date.now());
  const holds = Object.create(null);
  const counts = Object.create(null);
  const guarded = Object.create(null);
  const patched = [];
  let held = 0;
  const bump = (i) => {
    for (const h in holds) {
      const c = counts[h] || (counts[h] = new I32(3));
      c[i] += 1;
    }
  };
  const base = typeof g.EventTarget === 'function' ? g.EventTarget : null;
  const stop = base ? base.prototype : Object.prototype;
  const seen = (q) => {
    for (let i = 0; i < patched.length; i++) if (patched[i] === q) return true;
    return false;
  };
  const patchSend = (q) => {
    if (!q || !apply(hasOwn, q, ['send']) || seen(q)) return true;
    const send = q.send;
    if (typeof send !== 'function') return true;
    try {
      define(q, 'send', {
        value: function send_(...args) {
          if (held > 0) { bump(2); return undefined; }
          return apply(send, this, args);
        }, writable: true, configurable: true, enumerable: true,
      });
    } catch (e) { return false; }
    patched[patched.length] = q;
    return true;
  };
  const wrap = (name, slot) => {
    const inner = g[name];
    if (typeof inner !== 'function' || inner === guarded[name]) return true;
    const Guarded = {[name]: function (...args) {
      if (!new.target) {
        throw new TypeErr("Failed to construct '" + name + "': " +
          "Please use the 'new' operator");
      }
      if (held > 0) {
        bump(slot);
        throw new DOMEx(
          'A ' + name + ' cannot start while a checked save is held',
          'SecurityError');
      }
      return construct(
        inner, args, new.target === Guarded ? inner : new.target);
    }}[name];
    Guarded.prototype = inner.prototype;
    if (base) setProto(Guarded, base);
    const names = own(inner);
    for (let i = 0; i < names.length; i++) {
      const k = names[i];
      if (k === 'prototype' || k === 'length' || k === 'name') continue;
      try { define(Guarded, k, describe(inner, k)); } catch (e) { return false; }
    }
    // No prototype's constructor leads back to the unguarded one.
    for (let q = inner.prototype; q && q !== stop && q !== Object.prototype;
         q = protoOf(q)) {
      try {
        define(q, 'constructor', {
          value: Guarded, writable: true, configurable: true, enumerable: false,
        });
      } catch (e) { return false; }
      if (name === 'WebSocket' && !patchSend(q)) return false;
    }
    try {
      define(g, name, {
        value: Guarded, writable: true, configurable: true, enumerable: false,
      });
    } catch (e) { return false; }
    guarded[name] = Guarded;
    return true;
  };
  const kept = wrap('WebSocket', 0) && wrap('WebTransport', 0) &&
    wrap('RTCPeerConnection', 0) && wrap('webkitRTCPeerConnection', 0) &&
    wrap('Worker', 1) && wrap('SharedWorker', 1) &&
    (!g.RTCDataChannel || patchSend(g.RTCDataChannel.prototype));
  if (!kept) return -1;
  const zero = new I32(3);
  // Python's only way in. Every argument is a string, read as is (nothing
  // on the page's prototypes runs). A hold is ended only with the secret
  // whose hash came with it, which Python sends only to end it. The answer
  // is signed with the secret this guard was installed with, over what it
  // did and the nonce, so nothing else can answer for it.
  const control = function (op, x, extra, n) {
    if (typeof op !== 'string' || typeof x !== 'string' ||
        typeof extra !== 'string' || typeof n !== 'string') return -1;
    if (op === 'hold' || op === 'armed') {
      // A hold already taken under another commitment was taken by
      // something else: refuse, and Python stops holding on this browser.
      if (x in holds && holds[x] !== extra) return -1;
      if (!(x in holds)) { holds[x] = extra; held += 1; }
      if (op === 'hold') counts[x] = new I32(3);
    } else if (op === 'release' || op === 'released') {
      if (x in holds && sha(extra) === holds[x]) { delete holds[x]; held -= 1; }
    } else if (op !== 'read') {
      return -1;
    }
    const c = counts[x] || zero;
    const on = x in holds;
    const c0 = c[0], c1 = c[1], c2 = c[2];
    const commitment = on ? holds[x] : '';
    if (op === 'release' && !on) delete counts[x];
    // Signs everything the answer says and what the hold is bound to.
    const mac = sha(secret + '|' + n + '|' + doc + '|' + op + '|' + x + '|' +
      (on ? '1' : '0') + '|' + commitment + '|' + c0 + ',' + c1 + ',' + c2 +
      '|' + (early ? '1' : '0'));
    return [c0, c1, c2, early, doc, on, mac];
  };
  try {
    define(g, key, {
      value: control, writable: false, configurable: false, enumerable: false,
    });
  } catch (e) { return -1; }
  return control(op, x, extra, nonce);
}"""


def _ws_guard_call(
    key: str,
    secret: Optional[str],
    start: bool,
    op: str,
    hold: str = "",
    extra: str = "",
    nonce: str = "",
) -> str:
    """A call of the page-side guard as JavaScript source, every argument a
    literal (nothing passes through the page's objects on the way in)."""

    args = ", ".join(
        json.dumps(value) for value in (key, secret, start, op, hold, extra, nonce)
    )
    return f"({_WS_GUARD_JS})({args})"


def prepare_ws_guard(target: Any) -> str:
    """Install the page-side WebSocket guard on a browser context (once) and
    return its key. ``target`` is the context or one of its pages. Call it
    before the context's pages load anything, as
    :meth:`PlaywrightBackend.launch` and the CLI do: a document loaded
    before it can't hold a create-form save. It changes nothing while no
    save is held. Never raises: if it can't install, holding refuses."""

    return _ws_guard_secrets(target)[0]


def _ws_guard_secrets(target: Any) -> tuple[str, str, str]:
    """The context's guard key and the secrets its guards sign answers
    with, installing the guard on first use: ``proof`` (in the init script
    only, so only a guard installed at a document's start has it) and
    ``late`` (for a guard installed in a document already open)."""

    context = target
    if not hasattr(target, "new_page"):  # a page: guard its context
        context = getattr(target, "context", None)
    if context is not None:
        # The headers the app's own script sends, kept in memory for an API
        # step that must send them too (runtime/actuators/session_headers.py).
        from openadapt_flow.runtime.actuators import session_headers

        session_headers.arm(context)
    known = getattr(context, "_oaflow_ws_guard", None)
    if (
        isinstance(known, tuple)
        and len(known) == 3
        and all(isinstance(part, str) for part in known)
    ):
        return known
    secrets = (
        f"__oaflow_ws_{uuid.uuid4().hex}",
        uuid.uuid4().hex + uuid.uuid4().hex,
        uuid.uuid4().hex + uuid.uuid4().hex,
    )
    key, proof, _late = secrets
    try:
        context.add_init_script(_ws_guard_call(key, proof, True, "read"))
        context._oaflow_ws_guard = secrets
    except Exception:  # noqa: BLE001 - a stand-in context; holding refuses
        pass
    _click_guard_key(context)
    return secrets


def _click_guard_key(context: Any) -> Optional[str]:
    """The context's click-guard key (:data:`_CLICK_GUARD_JS`), installing
    the guard's init script on first use. None when it can't be installed;
    a guarded click then refuses. Documents opened before it have no guard,
    so a guarded click in one refuses too."""

    known = getattr(context, "_oaflow_click_guard", None)
    if isinstance(known, str):
        return known
    key = f"__oaflow_click_{uuid.uuid4().hex}"
    try:
        context.add_init_script(
            _CLICK_GUARD_JS
            % {"key": json.dumps(key), "max_look": LABEL_GUARD_MAX_NODES}
            # Names the guard's frames in a stack trace, for audits.
            + "\n//# sourceURL="
            + CLICK_GUARD_SOURCE_URL
            + "\n"
        )
        context._oaflow_click_guard = key
    except Exception:  # noqa: BLE001 - a stand-in context; guarding refuses
        return None
    return key


#: How long a write fence stays up after its action, so a request the action
#: queued just before the fence comes down is still caught.
WRITE_FENCE_TAIL_MS = 500


@dataclass
class LabelGuardReport:
    """What the click guard saw. ``refusal`` set means it never armed."""

    refusal: Optional[str] = None
    #: Each input the guard blocked, and why.
    violations: list[str] = field(default_factory=list)
    #: The input events that reached the guard.
    events: list[str] = field(default_factory=list)


@dataclass
class WriteFenceReport:
    """What a write fence saw. ``refusal`` set means it never went up."""

    refusal: Optional[str] = None
    #: Each write the fence stopped, and how.
    attempts: list[str] = field(default_factory=list)
    #: Every request the page made while the fence was up (``METHOD /path``),
    #: reads included, so a report can be reconciled with what was sent.
    requests: list[str] = field(default_factory=list)

    @property
    def held(self) -> bool:
        """The fence was up for the whole action and nothing tried to write."""

        return self.refusal is None and not self.attempts


def _wire_reasons(check: WireCheck, notes: list[str]) -> list[str]:
    """Each refusal says what happened: an aborted request never left."""

    return [
        f"{why}; it was cancelled before it left the page" for why in check.refused
    ] + notes
