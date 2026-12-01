"""What a person sees on a browser page, for the post-save screen check.

Functions over a Playwright page: :func:`post_save_view` reads the page as a
person sees it, :func:`document_marker` says which document it shows, and
:func:`reopen_view` reopens it on a fresh load in a new tab of the same
session. The runtime (:mod:`openadapt_flow.runtime.post_save_screen`) keeps
only counts and flags from what they return; the text stays in memory.
"""

from __future__ import annotations

import contextlib
from typing import Any, Optional

from openadapt_flow.runtime.post_save_screen import NOT_CHECKED

__all__ = ["document_marker", "post_save_view", "reopen_view"]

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


def post_save_view(page: Any) -> Optional[dict[str, Any]]:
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
        frames = [f for f in page.frames if not f.is_detached()]
    except Exception:
        return NOT_CHECKED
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
                return NOT_CHECKED
            if not shown:
                continue  # a hidden frame shows a person nothing
        try:
            view = frame.evaluate(_POST_SAVE_VIEW_JS)
        except Exception:
            return NOT_CHECKED
        if not isinstance(view, dict):
            return NOT_CHECKED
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


def document_marker(page: Any) -> Optional[dict[str, Any]]:
    """Which document the page shows: ``{"origin": <time origin>, "url"}``.

    Two markers with the same ``origin`` are the same document: the page
    was not loaded again in between (a single-page app only changed its
    route). None when the page can't be read.
    """
    try:
        marker = page.evaluate(
            "() => ({origin: performance.timeOrigin, url: location.href})"
        )
    except Exception:  # noqa: BLE001 - evidence only
        return NOT_CHECKED
    return marker if isinstance(marker, dict) else None


def reopen_view(page: Any, timeout_s: float = 10.0) -> Optional[dict[str, Any]]:
    """Reopen the page the save left, the way a person would, and read it.

    Loads the current URL in a new tab of the same browser session (a
    fresh GET page load that bypasses the cache) and returns its
    :func:`post_save_view`; the acting tab is left as it is. The caller
    decides whether reloading this URL is safe. None when the page can't
    be opened or read.
    """
    try:
        url = page.url
        context = page.context
    except Exception:  # noqa: BLE001 - evidence only
        return NOT_CHECKED
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return None
    fresh = None
    try:
        fresh = context.new_page()
        fresh.set_extra_http_headers(
            {"Cache-Control": "no-cache", "Pragma": "no-cache"}
        )
        fresh.set_viewport_size(page.viewport_size or {"width": 1280, "height": 800})
        fresh.goto(url, wait_until="load", timeout=timeout_s * 1000)
        # A page that never goes idle is read as it is.
        with contextlib.suppress(Exception):
            fresh.wait_for_load_state("networkidle", timeout=timeout_s * 1000)
        fresh.wait_for_timeout(250)
        return post_save_view(fresh)
    except Exception:  # noqa: BLE001 - evidence only
        return NOT_CHECKED
    finally:
        if fresh is not None:
            with contextlib.suppress(Exception):
                fresh.close()
