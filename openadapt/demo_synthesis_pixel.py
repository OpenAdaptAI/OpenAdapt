"""Run demo synthesis programs on a screen seen only as pixels.

:class:`PixelAnchorKernel` is the same ``ctx`` as
``demo_synthesis.PlaywrightAnchorKernel``, but it never reads text from the
app. It sees the app only as screenshots, finds text with local OCR, and acts
by clicking and typing at screen coordinates. That is what a client sees of a
remote desktop or a published app session, where no DOM or accessibility
tree reaches it. The runtime pieces of ``demo_synthesis`` (dialog handling,
``collect_paginated``, ``collect_list_and_detail``, the batch runner and its
receipts) run on it unchanged.

Anchor selectors in a pixel catalog:

``text:<label>``
    A control found by its visible label anywhere on screen.
``text:<label>@x,y,w,h``
    The same, only inside a screen region.
``region:x,y,w,h``
    A screen region. ``read_text`` returns its OCR text; ``click`` clicks
    its center (use it for input fields).
``rows:x,y,w,h``
    A list: each OCR row inside the region is one item.
``table:x,y,w,h``
    A table: the first OCR row holds the column headers.

A ``text:`` selector may end in ``#enabled`` or ``#disabled`` to match only
dark or only faint (low contrast) text, the way most apps draw a disabled
control.

Dialogs: a catalog's ``modal_selector`` of ``dim:<luma>`` says the app dims
the page behind a dialog. When the screen corners are darker than ``<luma>``
(0-255), the bright panel left in the middle is the dialog. Its OCR words are
what the branch table matches, and its options are the separate boxes on its
bottom row, as the PrepareCard extractor reads them. Dialogs that do not dim
the page are not detected by this rule.

Errors: a pixel catalog's ``error_selector`` must be a ``text:`` selector
with a label or a ``region:`` selector with a positive area (a ``region:``
counts any text inside it as an error). A catalog whose error message the
kernel cannot read is refused, rather than run with the error check skipped.

Writes: the kernel cannot see whether the app accepted a write, so it refuses
a catalog with any control marked ``commits``. It runs reading programs only.

Origin: the screen reports the origin of the app it shows (``origin()``).
The kernel is bound to one origin, given up front or pinned by the first
:meth:`PixelAnchorKernel.goto` from its target before the app is opened, and
halts with ``CROSS_ORIGIN`` before acting, reading a dialog or taking a
screenshot anywhere else.

Documents: the screen also counts the documents it has shown
(``generation()``), so a page that navigates away and back is told apart
from one that never moved. A screenshot is used only when the screen shows
the same origin and document before and after it (``NAVIGATED`` otherwise),
and text is typed only into the document the field was clicked in.

OCR line text often drops the spaces between words, so a ``text:`` label
matches with its case and spacing ignored, but never a space next to a digit
or any punctuation: "text:1.25 mg" never clicks "125 mg". A label shown on
more than one control is never clicked (``ANCHOR_AMBIGUOUS``). Identifiers are
never split: "A123" and "123A" each stay one identifier and never match "123".
The one exception is a field label the catalog declares on the identity
anchor (``identity_labels``): a header read as "MARENMRN4471029" gets its
spaces back around the declared "MRN", unless "MRN" follows a digit or
already shows as a word of its own (see :func:`ocr_word_breaks`).
Dialog prompts and every option label are compared as read, before
redaction, with only their spacing normalized, so "Confirm 1.25 mg?" never
passes for "Confirm 125 mg?" and one email address never passes for another.

Scale: screenshots are taken in CSS pixels, the units the mouse clicks in,
so OCR box centers land on the controls on a high-density display too.
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import io
import json
import math
import re
import sys
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from openadapt.demo_synthesis import (
    AnchorCatalog,
    DateParam,
    Escalation,
    InterruptState,
    ModalSnapshot,
    _copy_matches,
    _identity_matches,
    _origin_of,
    card_ocr_words,
    clear_interrupts,
    collect_list_and_detail,
    collect_paginated,
    item_digest_of,
    ocr_word,
    page_digest_of,
    step_with_interrupts,
)


class PixelScreen(Protocol):
    """Everything the pixel kernel may do to the app.

    A screen may also have ``click_in_place(x, y)``: press and release where
    the pointer already rests at ``(x, y)``, sending no pointer move (see
    :meth:`PlaywrightPixelScreen.click_in_place`). One without it never
    presses a control the pointer was brought onto and checked: its click
    would move the pointer again first, so that halts ``STALE_PAGE``.

    A screen may also have ``back()``: go back a page as its own Back
    control does (:meth:`PlaywrightPixelScreen.back`). One without it is
    sent the platform's Back keys (:data:`_BACK_KEYS`).
    """

    def screenshot(self) -> bytes: ...

    def click(self, x: int, y: int) -> None: ...

    def move(self, x: int, y: int) -> None:
        """Bring the pointer to ``(x, y)`` without pressing it."""
        ...

    def type_text(self, text: str) -> None: ...

    def press(self, key: str) -> None: ...

    def clipboard_write(self, text: str) -> None: ...

    def clipboard_read(self) -> str: ...

    def wait(self, seconds: float) -> None: ...

    def open(self, target: str) -> None:
        """Start the app again at ``target`` (used only to recover home)."""
        ...

    def origin(self) -> str:
        """Origin of the app the screen shows now (scheme, host and port)."""
        ...

    def generation(self) -> int:
        """Count of documents shown so far; it grows on every navigation,
        of the page or of a frame in it, including a redirect away and back
        to the same origin."""
        ...


#: True when the document that would receive input has the page's own
#: origin: the one under the point ``[x, y]``, or with no point the one
#: holding keyboard focus. Walks into open shadow roots and nested
#: same-origin frames; a frame
#: whose document cannot be reached (a cross-origin one) gives false, as do
#: shadow roots or frames nested deeper than it walks, and a point inside a
#: frame that is scaled, rotated or zoomed, whose own coordinates cannot be
#: told from the page's, or on a frame's border or padding. Reads origins
#: and styles only, never any text. A closed shadow root shows only its
#: host here: :meth:`PlaywrightPixelScreen._require_input_origin` also
#: checks every frame of another origin through Playwright.
INPUT_ORIGIN_JS = """
(point) => {
  let doc = document;
  let x = point ? point[0] : 0, y = point ? point[1] : 0;
  // True when nothing from ``node`` up to its document's root, across
  // shadow hosts, is transformed or zoomed.
  const flat = (node) => {
    for (let n = node; n; n = n.parentNode || n.host) {
      if (n.nodeType !== 1) continue;
      const st = n.ownerDocument.defaultView.getComputedStyle(n);
      for (const prop of ['transform', 'scale', 'rotate', 'translate']) {
        if (st[prop] && st[prop] !== 'none') return false;
      }
      if (st.zoom && st.zoom !== '1' && st.zoom !== 'normal') return false;
    }
    return true;
  };
  for (let depth = 0; depth < 32; depth++) {
    let el = point ? doc.elementFromPoint(x, y) : doc.activeElement;
    // An open shadow root shows its host here: look inside it, so a frame
    // in a web component is checked like one in the page.
    let s = 0;
    for (; s < 32 && el && el.shadowRoot; s++) {
      const root = el.shadowRoot;
      const inner = point ? root.elementFromPoint(x, y) : root.activeElement;
      if (!inner || inner === el) break;
      el = inner;
    }
    // Still on a shadow host after the last root walked: what is inside
    // was never checked.
    if (s === 32 && el && el.shadowRoot) return false;
    if (!el || !['IFRAME', 'FRAME'].includes(el.tagName)) {
      return doc.location.origin === document.location.origin;
    }
    let inner = null;
    try { inner = el.contentDocument; } catch (e) { inner = null; }
    if (!inner) return false;
    if (point) {
      const r = el.getBoundingClientRect();
      if (!flat(el) || Math.abs(r.width - el.offsetWidth) > 1
          || Math.abs(r.height - el.offsetHeight) > 1) {
        return false;
      }
      // The frame's document starts inside its border and its padding.
      const st = el.ownerDocument.defaultView.getComputedStyle(el);
      const pad = ['paddingLeft', 'paddingTop', 'paddingRight', 'paddingBottom']
        .map(p => parseFloat(st[p]));
      if (!pad.every(Number.isFinite)) return false;
      x -= r.left + el.clientLeft + pad[0];
      y -= r.top + el.clientTop + pad[1];
      // On the border or the padding: no document of the frame is there.
      if (x < 0 || y < 0 || x >= el.clientWidth - pad[0] - pad[2]
          || y >= el.clientHeight - pad[1] - pad[3]) {
        return false;
      }
    }
    doc = inner;
  }
  return false;
}
"""

#: The frame's real origin and whether it holds focus. Run in an isolated
#: world, where page script that redefines ``window.origin`` or
#: ``document.hasFocus`` changes nothing.
FRAME_TRUTH_JS = "[window.origin, document.hasFocus()]"

#: Addresses that name no origin of their own: the frame's real origin is
#: whatever the browser gave its document (an opaque one when sandboxed).
_ORIGINLESS_SCHEMES = ("about:", "data:", "blob:", "javascript:")


class PlaywrightPixelScreen:
    """A :class:`PixelScreen` on a Playwright page, with no DOM text reads.

    Screenshots, mouse, keyboard and the clipboard, plus the address bar for
    the origin. Every navigation, of the page or of any frame in it, counts
    as a new document: a frame that changes during OCR changes the screen
    the capture showed. Before
    a click, a key press and each typed key, it reads the origin of the frame that would
    receive the input (:data:`INPUT_ORIGIN_JS`, origins only), and checks
    every frame in the page, so one inside a closed shadow root is seen too:
    a frame from another origin (an opaque one, a sandboxed srcdoc frame,
    included) under the point or holding focus halts ``CROSS_ORIGIN`` before
    any input is sent. On Chromium each frame's origin and focus come from
    the browser (DevTools), never from the frame's own script, frames run
    out of process included; without DevTools, a frame whose address names
    no origin counts as foreign, and a foreign frame as holding focus.
    """

    def __init__(self, page: Any, base: str = "") -> None:
        self.page = page
        self.base = base
        self._generation = 0
        self._cdp: Any = None
        #: Isolated-world context per (session, frame), for the generation
        #: it was made in.
        self._worlds: dict[tuple[int, str], int] = {}
        self._worlds_generation = -1
        #: A DevTools session per frame running out of process (None for a
        #: frame in its parent's process), for the generation it was made in.
        self._frame_sessions: dict[Any, Any] = {}
        self._frame_sessions_generation = -1
        page.on("framenavigated", self._on_navigated)

    def _on_navigated(self, frame: Any) -> None:
        self._generation += 1

    def screenshot(self) -> bytes:
        # CSS pixels, the units mouse.click takes: at a device scale factor
        # of 2 a device-pixel capture would put every OCR box twice as far.
        return self.page.screenshot(scale="css")

    def _devtools(self) -> Any:
        """A DevTools session on the page, or None where there is none.

        Another browser than Chromium, or a page with no
        ``context.new_cdp_session`` (a test double), has none; the frame
        checks then fall back to addresses. A Chromium session that cannot
        be opened raises: the caller halts on it.
        """
        if self._cdp is None:
            context = getattr(self.page, "context", None)
            browser = getattr(context, "browser", None)
            kind = getattr(getattr(browser, "browser_type", None), "name", "chromium")
            factory = getattr(context, "new_cdp_session", None)
            if kind != "chromium" or not callable(factory):
                return None
            self._cdp = factory(self.page)
        return self._cdp

    def _frame_truth(self, cdp: Any, frame_id: str) -> tuple[Any, Any]:
        """``(origin, has_focus)`` of a frame, read in an isolated world."""
        from playwright.sync_api import Error as PlaywrightError

        if self._worlds_generation != self._generation:
            self._worlds = {}
            self._worlds_generation = self._generation
        key = (id(cdp), frame_id)
        for attempt in range(2):
            context = self._worlds.get(key)
            if context is None:
                world = cdp.send(
                    "Page.createIsolatedWorld",
                    {"frameId": frame_id, "worldName": "openadapt-origin"},
                )
                context = int(world["executionContextId"])
                self._worlds[key] = context
            try:
                answer = cdp.send(
                    "Runtime.evaluate",
                    {
                        "expression": FRAME_TRUTH_JS,
                        "contextId": context,
                        "returnByValue": True,
                    },
                )
            except PlaywrightError:
                # The world went with a document the frame since replaced.
                self._worlds.pop(key, None)
                if attempt:
                    raise
                continue
            value = answer.get("result", {}).get("value")
            if not isinstance(value, list) or len(value) != 2:
                raise ValueError("the frame did not report its origin")
            return value[0], value[1]
        raise AssertionError("unreachable")

    def _check_devtools_frames(
        self, cdp: Any, own: str, point: tuple[int, int] | None
    ) -> None:
        """Halt when a frame of another origin would take the input.

        Every frame in the browser's own frame tree, closed shadow roots and
        nested frames included, then every frame running out of process
        (another site, under site isolation), which that tree leaves out:
        each through a DevTools session of its own. A frame is foreign when
        the browser's ``securityOrigin`` names another origin, or its
        document's origin read in an isolated world is not ``own`` (a
        sandboxed srcdoc frame reports ``"null"`` there whatever its script
        defines). Its focus comes from the isolated world, never from the
        frame's own script. Every frame Playwright lists must have been
        checked this way. Anything that cannot be read halts.
        """
        tree = cdp.send("Page.getFrameTree")["frameTree"]
        checked = self._check_frame_tree(
            cdp, tree.get("childFrames", []), own, point, None
        )
        listed = 0
        for frame in list(self.page.frames):
            if frame.parent_frame is None or frame.is_detached():
                continue
            listed += 1
            session = self._frame_session(frame)
            if session is None:
                continue  # in its parent's process: in the tree above
            inside = None
            if point is not None:
                # The owner element lives in the parent's document, so
                # Playwright can lay it out wherever that runs.
                box = frame.frame_element().bounding_box()
                x, y = point
                inside = box is None or (
                    box["x"] - 1 <= x <= box["x"] + box["width"] + 1
                    and box["y"] - 1 <= y <= box["y"] + box["height"] + 1
                )
            root = session.send("Page.getFrameTree")["frameTree"]
            checked += self._check_frame_tree(session, [root], own, point, inside)
        if listed > checked:
            raise Escalation("CROSS_ORIGIN", "a frame was not checked by the browser")

    def _check_frame_tree(
        self,
        cdp: Any,
        nodes: list[Any],
        own: str,
        point: tuple[int, int] | None,
        inside: bool | None,
    ) -> int:
        """Check ``nodes`` and every frame under them; return how many.

        A frame's box comes from its owner element as the browser lays it
        out, unless ``inside`` already says whether the point falls in the
        out-of-process frame these all sit in.
        """
        pending = list(nodes)
        count = 0
        while pending:
            node = pending.pop()
            pending.extend(node.get("childFrames", []))
            count += 1
            frame = node["frame"]
            claimed = str(frame.get("securityOrigin", ""))
            origin, focused = self._frame_truth(cdp, str(frame["id"]))
            if claimed in ("://", own) and origin == own:
                continue
            if point is None:
                hit = focused is not False
            elif inside is not None:
                hit = inside
            else:
                owner = cdp.send("DOM.getFrameOwner", {"frameId": frame["id"]})
                quad = cdp.send(
                    "DOM.getBoxModel", {"backendNodeId": owner["backendNodeId"]}
                )["model"]["border"]
                xs, ys = quad[0::2], quad[1::2]
                x, y = point
                hit = (
                    min(xs) - 1 <= x <= max(xs) + 1 and min(ys) - 1 <= y <= max(ys) + 1
                )
            if hit:
                raise Escalation("CROSS_ORIGIN", "input would reach another origin")
        return count

    def _frame_session(self, frame: Any) -> Any:
        """A DevTools session on ``frame`` if it runs out of process, else None."""
        from playwright.sync_api import Error as PlaywrightError

        if self._frame_sessions_generation != self._generation:
            for session in self._frame_sessions.values():
                if session is not None:
                    with contextlib.suppress(Exception):
                        session.detach()
            self._frame_sessions = {}
            self._frame_sessions_generation = self._generation
        if frame not in self._frame_sessions:
            try:
                session = self.page.context.new_cdp_session(frame)
            except PlaywrightError as exc:
                if "does not have a separate CDP session" not in str(exc):
                    raise
                session = None
            self._frame_sessions[frame] = session
        return self._frame_sessions[frame]

    def _frame_is_foreign(self, frame: Any, own: str, *, browser_checked: bool) -> bool:
        """True unless ``frame`` is shown to be on the page's own origin.

        Without ``browser_checked`` (no DevTools read its origin in an
        isolated world) every frame counts as foreign: a sandboxed frame at
        the page's own address runs with an opaque origin, and the origin
        its script reports is its to make up. With it, an address that names
        no origin (about:srcdoc, about:blank, data:, blob:) or another one
        counts as foreign too.
        """
        if not browser_checked:
            return True
        url = str(frame.url)
        return url.startswith(_ORIGINLESS_SCHEMES) or _origin_of(url) != own

    def _require_input_origin(self, point: tuple[int, int] | None) -> None:
        """Halt unless the frame that would receive input is the page's own.

        The DOM walk (:data:`INPUT_ORIGIN_JS`) cannot see into a closed
        shadow root, so every frame is checked too: with DevTools, through
        the browser's frame trees (:meth:`_check_devtools_frames`). With a
        point, every frame Playwright lists is checked by its address as
        well: a foreign one whose box holds the point (or whose box cannot
        be read) halts. Without DevTools no frame's origin can be proven,
        so every frame counts as foreign, whatever its address: one whose
        box holds the point halts it, and any frame halts a key (its own
        script's word on focus is never taken). A frame whose origin, box or
        focus cannot be read halts too.
        """
        point_arg = list(point) if point else None
        if self.page.evaluate(INPUT_ORIGIN_JS, point_arg) is not True:
            raise Escalation("CROSS_ORIGIN", "input would reach another origin")
        own = _origin_of(self.page.url)
        try:
            cdp = self._devtools()
            if cdp is not None:
                self._check_devtools_frames(cdp, own, point)
        except Escalation:
            raise
        except Exception as exc:
            raise Escalation(
                "CROSS_ORIGIN", "a frame's origin could not be checked"
            ) from exc
        for frame in list(self.page.frames):
            if frame.parent_frame is None or frame.is_detached():
                continue
            url = str(frame.url)
            if cdp is not None and (
                point is None or url.startswith(_ORIGINLESS_SCHEMES)
            ):
                continue  # its real origin and focus were read from the browser
            try:
                if not self._frame_is_foreign(
                    frame, own, browser_checked=cdp is not None
                ):
                    continue
                if point is None:
                    # No browser to ask: the frame's own script could deny
                    # holding focus, so a foreign frame counts as holding it.
                    hit = True
                else:
                    box = frame.frame_element().bounding_box()
                    x, y = point
                    hit = box is None or (
                        box["x"] - 1 <= x <= box["x"] + box["width"] + 1
                        and box["y"] - 1 <= y <= box["y"] + box["height"] + 1
                    )
            except Exception as exc:
                # A frame that cannot be checked could take the input.
                raise Escalation(
                    "CROSS_ORIGIN", "a frame of another origin could not be checked"
                ) from exc
            if hit:
                raise Escalation("CROSS_ORIGIN", "input would reach another origin")

    def click(self, x: int, y: int, expected_generation: int | None = None) -> None:
        """Click ``[x, y]`` if the screen still shows the expected document.

        ``expected_generation`` is the generation the caller found the point
        on (by default the one shown now). The origin check yields to
        Playwright, which may only then deliver a frame navigation that
        happened earlier: the generation is checked again after it, right
        before the click is sent.
        """
        if expected_generation is None:
            expected_generation = self._generation
        if self._generation != expected_generation:
            raise Escalation("NAVIGATED", "the page changed before the click")
        self._require_input_origin((x, y))
        if self._generation != expected_generation:
            raise Escalation("NAVIGATED", "the page changed before the click")
        self.page.mouse.click(x, y)

    def click_in_place(
        self, x: int, y: int, expected_generation: int | None = None
    ) -> None:
        """Press and release where the pointer rests at ``[x, y]``, checked as
        :meth:`click` is. No pointer move is sent: Chromium dispatches a
        ``pointermove`` for ``mouse.click(x, y)`` even with the pointer
        already there, and a page may change the item on it."""
        if expected_generation is None:
            expected_generation = self._generation
        if self._generation != expected_generation:
            raise Escalation("NAVIGATED", "the page changed before the click")
        self._require_input_origin((x, y))
        if self._generation != expected_generation:
            raise Escalation("NAVIGATED", "the page changed before the click")
        self.page.mouse.down()
        self.page.mouse.up()

    def move(self, x: int, y: int, expected_generation: int | None = None) -> None:
        """Move the pointer to ``[x, y]``, pressing nothing; checked as
        :meth:`click` is, since the pointer's arrival is input too."""
        if expected_generation is None:
            expected_generation = self._generation
        if self._generation != expected_generation:
            raise Escalation("NAVIGATED", "the page changed before the pointer moved")
        self._require_input_origin((x, y))
        if self._generation != expected_generation:
            raise Escalation("NAVIGATED", "the page changed before the pointer moved")
        self.page.mouse.move(x, y)

    def type_text(self, text: str, expected_generation: int | None = None) -> None:
        """Type ``text`` one key at a time into the expected document.

        A page that navigates mid-typing gets no further keys, and a focus
        moved into a foreign frame gets none. As for :meth:`click`, the
        generation is checked again after the origin check yields, right
        before each key is sent.
        """
        start = self._generation if expected_generation is None else expected_generation
        for char in text:
            if self._generation != start:
                raise Escalation("NAVIGATED", "the page changed while typing")
            self._require_input_origin(None)
            if self._generation != start:
                raise Escalation("NAVIGATED", "the page changed while typing")
            self.page.keyboard.type(char)

    def press(self, key: str, expected_generation: int | None = None) -> None:
        """Press ``key`` if the screen still shows the expected document."""
        if expected_generation is None:
            expected_generation = self._generation
        if self._generation != expected_generation:
            raise Escalation("NAVIGATED", "the page changed before the key press")
        self._require_input_origin(None)
        if self._generation != expected_generation:
            raise Escalation("NAVIGATED", "the page changed before the key press")
        self.page.keyboard.press(key)

    def back(self, expected_generation: int | None = None) -> None:
        """Go back a page, as the browser's Back button does, if the screen
        still shows the expected document. No key does it: Playwright's keys
        reach the page, never the browser's own shortcuts (``Alt+Left``, or
        ``Cmd+[`` on macOS), so headless Chromium stays where it is."""
        if expected_generation is None:
            expected_generation = self._generation
        if self._generation != expected_generation:
            raise Escalation("NAVIGATED", "the page changed before going back")
        self._require_input_origin(None)
        if self._generation != expected_generation:
            raise Escalation("NAVIGATED", "the page changed before going back")
        self.page.go_back()

    def clipboard_write(self, text: str) -> None:
        self.page.evaluate("s => navigator.clipboard.writeText(s)", text)

    def clipboard_read(self) -> str:
        return str(self.page.evaluate("() => navigator.clipboard.readText()"))

    def wait(self, seconds: float) -> None:
        self.page.wait_for_timeout(int(seconds * 1000))

    def open(self, target: str) -> None:
        self.page.goto(urllib.parse.urljoin(self.base, target))

    def origin(self) -> str:
        return _origin_of(self.page.url)

    def generation(self) -> int:
        return self._generation


def _takes_generation(screen: Any, name: str) -> bool:
    """True when ``screen.<name>`` accepts ``expected_generation``."""
    try:
        params = inspect.signature(getattr(screen, name, None)).parameters
    except (TypeError, ValueError):
        return False
    return "expected_generation" in params


def _compact(text: str) -> str:
    return re.sub(r"[\W_]+", "", str(text).casefold())


def ocr_word_breaks(text: str, labels: Sequence[str] = ()) -> str:
    """Put back the spaces OCR drops around a declared field label.

    With ``labels=("MRN",)``, "MAREN MRN4471029" gets "MAREN MRN 4471029"
    and "MARENMRN4471029" gets "MAREN MRN 4471029", so an identity check
    that needs whole words still finds the name and the MRN. A label is
    split out of a word only when it is followed by a letter or digit, is
    not preceded by a digit, and does not already show as a word of its own
    in ``text``: "A12MRN345" is one identifier, so neither it nor
    "SYNTH MRN A12MRN345" ever shows "345". A label that occurs more than
    once anywhere in ``text`` is never split, since which one is the label
    cannot be told: "SYNTH MRNA12XMRN345" stays as it is, and so does
    "SYNTH ABABA123" with ``labels=("ABA",)``. Nothing else is
    split: "A123" and "123A" each stay one identifier, so neither matches
    "123".
    """
    for label in labels:
        label = label.strip()
        if not label:
            continue
        escaped = re.escape(label)
        # Overlapping starts count too: "ABA" starts twice in "ABABA".
        if len(re.findall("(?=" + escaped + ")", text, flags=re.I)) > 1:
            continue
        standalone = r"(?<![^\W_])" + escaped + r"(?![^\W_])"
        if re.search(standalone, text, flags=re.I):
            continue
        glued = r"(?<![0-9])" + escaped + r"(?=[^\W_])"

        def spaced(m: re.Match[str]) -> str:
            before = m.start() > 0 and m.string[m.start() - 1].isalpha()
            return (" " if before else "") + m.group(0) + " "

        text = re.sub(glued, spaced, text, flags=re.I)
    return text


def local_ocr(png: bytes) -> list[Any]:
    """OCR a screenshot with openadapt-flow's local engine."""
    from openadapt_flow.pixel_prepare_card import OcrWord
    from openadapt_flow.vision.ocr import ocr

    words = []
    for line in ocr(png):
        x, y, w, h = line.region
        words.append(
            OcrWord(
                text=" ".join(line.text.split()),
                x=int(x),
                y=int(y),
                width=int(w),
                height=int(h),
                confidence=float(line.confidence),
            )
        )
    return [w for w in words if w.text]


@dataclass(frozen=True)
class _Selector:
    kind: str
    label: str = ""
    region: tuple[int, int, int, int] | None = None
    ink: str = ""


def _parse_region(box: str) -> tuple[int, int, int, int]:
    """``x,y,w,h``: four finite numbers with a positive width and height."""
    try:
        values = [float(v) for v in box.split(",")]
    except ValueError:
        raise ValueError(f"a region needs x,y,w,h numbers: {box!r}") from None
    if len(values) != 4 or not all(math.isfinite(v) for v in values):
        raise ValueError(f"a region needs four finite numbers x,y,w,h: {box!r}")
    x, y, w, h = (int(v) for v in values)
    if w <= 0 or h <= 0:
        raise ValueError(f"a region needs a positive width and height: {box!r}")
    return x, y, w, h


def _parse_selector(selector: str) -> _Selector:
    kind, _, rest = selector.partition(":")
    ink = ""
    if kind == "text" and rest.endswith(("#enabled", "#disabled")):
        rest, _, ink = rest.rpartition("#")
    region = None
    label = rest
    if kind == "text":
        if "@" in rest:
            label, _, box = rest.rpartition("@")
            region = _parse_region(box)
        if not label.strip():
            raise ValueError(f"a text selector needs a label: {selector!r}")
    elif kind in ("region", "rows", "table"):
        region = _parse_region(rest)
        label = ""
    else:
        raise ValueError(f"unknown pixel selector kind: {kind}")
    return _Selector(kind, label, region, ink)


def _spaced(text: str) -> str:
    """``text`` case-folded with each run of spacing made one space.

    Punctuation and digits are kept as they are: "1.25" never equals "125".
    """
    return " ".join(str(text).casefold().split())


def _spacing(text: str) -> str:
    """``text`` with each run of spacing made one space; nothing else changes."""
    return " ".join(str(text).split())


def _ordered_digest(texts: Sequence[str]) -> str:
    """A digest of ``texts`` in order, each with only its spacing normalized.

    Punctuation, case and the boundaries between the texts are kept: rows
    "1.25 mg" and "125 mg" swapped give another digest.
    """
    data = json.dumps([_spacing(t) for t in texts], ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _label_matches(text: str, label: str) -> bool:
    """True when OCR ``text`` reads as the control label ``label``.

    Case and spacing may differ, since OCR drops spaces between words, but
    not next to a digit, and punctuation is kept: "1.25 mg" never matches
    "125 mg" or "1 25 mg".
    """
    return _copy_matches(_spaced(text), _spaced(label), ocr_spacing=True)


def _dialog_key(snap: ModalSnapshot) -> tuple[str, tuple[str, ...]]:
    """A dialog as read, before redaction: its prompt and its control labels.

    The prompt is the text of the words that are not controls; the labels
    are every control in reading order. Only spacing is normalized, so two
    different email addresses never compare equal here, unlike the
    redacted options of the PrepareCard, and case is kept: "aB12" and
    "Ab12" are two different records.
    """
    rows = [w for row in _rows(snap.words) for w in row]
    prompt = [w.text for w in rows if not getattr(w, "interactive", False)]
    labels = [w.text for w in rows if getattr(w, "interactive", False)]
    return _spacing(" ".join(prompt)), tuple(_spacing(t) for t in labels)


def _center(word: Any) -> tuple[int, int]:
    return int(word.x + word.width / 2), int(word.y + word.height / 2)


def _inside(word: Any, region: tuple[int, int, int, int] | None) -> bool:
    if region is None:
        return True
    cx, cy = _center(word)
    x, y, w, h = region
    return x <= cx < x + w and y <= cy < y + h


def _label_extent(
    found: Sequence[Any],
    words: Sequence[Any],
    region: tuple[int, int, int, int] | None = None,
) -> tuple[int, int, int, int]:
    """The box, ``(left, top, right, bottom)``, of a label read as ``found``
    and the ``words`` on its line that run on from it, each less than a
    line's height from the last: OCR may read "Copy note 1" as words apart,
    only "Copy" matching the selector. A declared ``region`` no taller than
    two of the label's lines is the control's own box: every word on the
    label's line in it is the label, however far apart ("Copy note    1").
    A taller one is only where to look, the label's line shared with
    others (a status beside it)."""
    left = min(w.x for w in found)
    top = min(w.y for w in found)
    right = max(w.x + w.width for w in found)
    bottom = max(w.y + w.height for w in found)
    own_box = region is not None and region[3] <= 2 * (bottom - top)
    grown = True
    while grown:
        grown = False
        gap = bottom - top
        for w in words:
            cy = w.y + w.height / 2
            if (
                top <= cy <= bottom
                and (own_box or (w.x <= right + gap and w.x + w.width >= left - gap))
                and (w.x < left or w.x + w.width > right)
            ):
                left, right = min(left, w.x), max(right, w.x + w.width)
                grown = True
    return left, top, right, bottom


def _rows(words: Sequence[Any]) -> list[list[Any]]:
    """Group words into rows by vertical center, each row sorted left to right."""
    rows: list[list[Any]] = []
    for word in sorted(words, key=lambda w: (w.y + w.height / 2, w.x)):
        cy = word.y + word.height / 2
        if rows:
            last = rows[-1]
            lcy = sum(w.y + w.height / 2 for w in last) / len(last)
            if abs(cy - lcy) <= max(6.0, 0.5 * min(word.height, last[0].height)):
                last.append(word)
                continue
        rows.append([word])
    return [sorted(r, key=lambda w: w.x) for r in rows]


def _gray(png: bytes) -> Any:
    import numpy as np
    from PIL import Image

    with Image.open(io.BytesIO(png)) as img:
        return np.asarray(img.convert("L"), dtype=np.int16)


def ink_contrast(png: bytes, word: Any) -> float:
    """Spread between text ink and background inside a word box (0-255)."""
    import numpy as np

    gray = _gray(png)
    crop = gray[
        max(0, word.y) : max(0, word.y) + max(1, word.height),
        max(0, word.x) : max(0, word.x) + max(1, word.width),
    ]
    if crop.size == 0:
        return 0.0
    lo, hi = np.percentile(crop, [2, 98])
    return float(hi - lo)


def control_pieces(png: bytes, word: Any) -> list[tuple[int, int]]:
    """Column ranges of the separate controls inside one OCR box.

    OCR can return one box for two buttons whose borders are 10 px apart.
    The box is cut where a column is dark across a band reaching half a text
    height above and below the text (a control border; glyphs stay inside the
    text box), and inside any run without ink longer than 1.2 text heights.
    Returns one range when nothing separates the text.
    """
    import numpy as np

    gray = _gray(png)
    img_h, img_w = gray.shape
    x0, x1 = max(0, word.x), min(img_w, word.x + word.width)
    h = max(1, word.height)
    top, bot = max(0, word.y - h // 2), min(img_h, word.y + h + h // 2)
    band = gray[top:bot, x0:x1]
    text = gray[max(0, word.y) : min(img_h, word.y + h), x0:x1]
    if band.size == 0 or text.size == 0:
        return [(x0, x1)]
    level = float(np.median(band)) - 60
    border = (band < level).mean(axis=0) >= 0.9
    ink = (text < level).any(axis=0) & ~border
    sep = border.copy()
    run = 0
    for i in range(len(ink) + 1):
        if i < len(ink) and not ink[i]:
            run += 1
            continue
        if run > 1.2 * h:
            sep[i - run : i] = True
        run = 0
    pieces = []
    start = None
    for i, is_sep in enumerate(list(sep) + [True]):
        if not is_sep and start is None:
            start = i
        elif is_sep and start is not None:
            if ink[start:i].any():
                pieces.append((x0 + start, x0 + i))
            start = None
    return pieces or [(x0, x1)]


def inside_control(png: bytes, word: Any) -> bool:
    """True when a word sits inside a drawn control such as a button.

    Looks at the pixel row a quarter text height above the word. A control's
    border or fill edge shows as a sharp step in that row within three text
    heights to the left and to the right of the word; plain text on a
    uniform panel has none.
    """
    import numpy as np

    gray = _gray(png)
    img_h, img_w = gray.shape
    h = max(1, word.height)
    y = word.y - max(2, h // 4)
    if y < 0:
        return False
    left = gray[y, max(0, word.x - 3 * h) : max(0, word.x)]
    right = gray[
        y, min(img_w, word.x + word.width) : min(img_w, word.x + word.width + 3 * h)
    ]
    steps = [np.abs(np.diff(side)).max(initial=0) for side in (left, right)]
    return all(step > 12 for step in steps)


def dialog_panel(
    png: bytes, *, corner_luma: int, corner_px: int = 16
) -> tuple[int, int, int, int] | None:
    """Box of the bright panel on a dimmed screen, or None when not dimmed."""
    import numpy as np

    gray = _gray(png)
    h, w = gray.shape
    c = corner_px
    corners = [
        gray[:c, :c],
        gray[:c, w - c :],
        gray[h - c :, :c],
        gray[h - c :, w - c :],
    ]
    level = float(np.mean([p.mean() for p in corners]))
    if level >= corner_luma:
        return None
    mask = gray > level + 80
    if not mask.any():
        return None
    ys = np.where(mask.any(axis=1))[0]
    xs = np.where(mask.any(axis=0))[0]
    x0, x1, y0, y1 = int(xs[0]), int(xs[-1]), int(ys[0]), int(ys[-1])
    if (x1 - x0) * (y1 - y0) < 0.01 * w * h:
        return None
    return x0, y0, x1 - x0 + 1, y1 - y0 + 1


class PixelAnchorKernel:
    """The ``ctx`` a program runs against, on screenshots, OCR and clicks only."""

    def __init__(
        self,
        screen: PixelScreen,
        catalog: AnchorCatalog,
        interrupts: InterruptState,
        *,
        today: DateParam | None = None,
        ocr_fn: Callable[[bytes], Sequence[Any]] | None = None,
        settle_polls: int = 40,
        settle_s: float = 0.05,
        disabled_contrast: float = 140.0,
        origin: str | None = None,
    ) -> None:
        import datetime as dt

        self.screen = screen
        self.catalog = catalog
        self.interrupts = interrupts
        self.today = today or DateParam(dt.date.today())
        self.ocr_fn = ocr_fn or local_ocr
        self.settle_polls = settle_polls
        self.settle_s = settle_s
        self.disabled_contrast = disabled_contrast
        self._ocr_cache: dict[str, list[Any]] = {}
        #: Same counters as the Playwright kernel. No control commits here, so
        #: ``commits_sent`` stays 0; ``rejections`` counts error messages seen.
        self.commits_sent = 0
        self.rejections = 0
        #: The batch runner sets this before a write; never called here.
        self.before_commit: Callable[[], None] | None = None
        if origin and _origin_of(origin) != origin:
            raise ValueError(f"origin must be scheme://host[:port]: {origin!r}")
        self.bound_origin = origin or None
        # A class declared a PixelScreen that leaves out ``generation``
        # inherits the protocol's empty one, which tells no document: every
        # document would pass for the one first shown.
        if not callable(getattr(screen, "generation", None)) or (
            getattr(type(screen), "generation", None) is PixelScreen.generation
        ):
            raise ValueError("a pixel screen must report generation()")
        self._click_takes_generation = _takes_generation(screen, "click")
        self._move_takes_generation = _takes_generation(screen, "move")
        self._in_place_takes_generation = _takes_generation(screen, "click_in_place")
        #: Where the pointer was last moved to, pressing nothing; None once a
        #: click (a dialog answered) may have taken it elsewhere.
        self.pointer_at: tuple[int, int] | None = None
        self._keys_take_generation = _takes_generation(
            screen, "type_text"
        ) and _takes_generation(screen, "press")
        #: The dialog :meth:`probe_modal` read last; an answer is clicked only
        #: on that same dialog. ``_probed_key`` is its raw prompt and control
        #: labels (:func:`_dialog_key`), kept in memory only, never exported.
        self._probed: ModalSnapshot | None = None
        self._probed_key: tuple[str, tuple[str, ...]] | None = None
        kind, _, luma = catalog.modal_selector.partition(":")
        if kind != "dim":
            raise ValueError("a pixel catalog needs modal_selector 'dim:<luma>'")
        self.corner_luma = int(luma)
        if not catalog.error_selector.startswith(("text:", "region:")):
            raise ValueError(
                "a pixel catalog needs a 'text:' or 'region:' error_selector"
            )
        try:
            _parse_selector(catalog.error_selector)
        except ValueError as exc:
            raise ValueError(f"unreadable error_selector: {exc}") from None
        if catalog.has_commits:
            raise ValueError(
                "the pixel kernel cannot confirm a write; "
                "it runs catalogs with no committing control only"
            )

    # -- origin -------------------------------------------------------------
    def require_origin(self) -> None:
        """Halt unless the screen shows the bound origin."""
        if self.bound_origin is None:
            raise Escalation("ORIGIN_NOT_PINNED", "open the app with goto first")
        if self.screen.origin() != self.bound_origin:
            raise Escalation("CROSS_ORIGIN", "the screen left the authorized origin")

    def on_origin(self) -> bool:
        """True when the kernel is bound and the screen shows that origin."""
        return self.bound_origin is not None and (
            self.screen.origin() == self.bound_origin
        )

    def _generation(self) -> int:
        """The document the screen shows (its ``generation()``). One that
        tells none (None, or anything but a count) halts ``NAVIGATED``:
        nothing it shows can be told from what it showed before."""
        gen = self.screen.generation()
        if not isinstance(gen, int) or isinstance(gen, bool):
            raise Escalation("NAVIGATED", "the screen tells no document it shows")
        return gen

    def _document(self) -> tuple[str, int]:
        return self.screen.origin(), self._generation()

    def require_document(self) -> tuple[str, int]:
        """Halt unless on the bound origin; return its ``(origin, generation)``."""
        self.require_origin()
        doc = self._document()
        if doc[0] != self.bound_origin:
            raise Escalation("CROSS_ORIGIN", "the screen left the authorized origin")
        return doc

    def require_same_document(self, doc: tuple[str, int], why: str) -> None:
        """Halt unless the screen still shows document ``doc``."""
        now = self._document()
        if now[0] != self.bound_origin:
            raise Escalation("CROSS_ORIGIN", "the screen left the authorized origin")
        if now != doc:
            raise Escalation("NAVIGATED", why)

    # -- reading the screen -------------------------------------------------
    def _words(self, png: bytes) -> list[Any]:
        key = hashlib.sha256(png).hexdigest()
        if key not in self._ocr_cache:
            if len(self._ocr_cache) > 64:
                self._ocr_cache.clear()
            self._ocr_cache[key] = list(self.ocr_fn(png))
        return self._ocr_cache[key]

    def _find(self, anchor_id: str, png: bytes | None = None) -> list[Any]:
        sel = _parse_selector(self.catalog.spec(anchor_id).selector)
        png = png if png is not None else self.screenshot()
        words = [w for w in self._words(png) if _inside(w, sel.region)]
        if sel.kind != "text":
            return words
        found = [w for w in words if _label_matches(w.text, sel.label)]
        if sel.ink:
            disabled = sel.ink == "disabled"
            found = [
                w
                for w in found
                if (ink_contrast(png, w) < self.disabled_contrast) == disabled
            ]
        return found

    def _anchor_text(self, anchor_id: str, png: bytes | None = None) -> str:
        words = self._find(anchor_id, png)
        return " ".join(" ".join(w.text for w in row) for row in _rows(words))

    def _send_press(self, key: str, doc: tuple[str, int]) -> None:
        """Press ``key`` on document ``doc``; see :meth:`_send_click`."""
        if self._keys_take_generation:
            self.screen.press(key, expected_generation=doc[1])  # type: ignore[call-arg]
        else:
            self.screen.press(key)

    def _send_text(self, text: str, doc: tuple[str, int]) -> None:
        """Type ``text`` into document ``doc``; see :meth:`_send_click`."""
        if self._keys_take_generation:
            self.screen.type_text(text, expected_generation=doc[1])  # type: ignore[call-arg]
        else:
            self.screen.type_text(text)

    def _send_click(self, point: tuple[int, int], doc: tuple[str, int]) -> None:
        """Click ``point`` on document ``doc``, already checked by the caller.

        A screen that can check the generation itself
        (:class:`PlaywrightPixelScreen`) gets it, so a navigation it learns of
        only while checking the input origin halts ``NAVIGATED`` before the
        click is sent.
        """
        self.pointer_at = None
        if self._click_takes_generation:
            self.screen.click(*point, expected_generation=doc[1])  # type: ignore[call-arg]
        else:
            self.screen.click(*point)

    def _send_press_in_place(
        self, point: tuple[int, int], doc: tuple[str, int]
    ) -> None:
        """Press at ``point`` on document ``doc`` where :meth:`_send_move` left
        the pointer, moving it nowhere; ``STALE_PAGE`` once anything else may
        have moved it (a dialog's answer clicked), nothing pressed."""
        if self.pointer_at != point:
            raise Escalation("STALE_PAGE", "the pointer was moved off the control")
        press = getattr(self.screen, "click_in_place", None)
        if not callable(press):
            # Its click moves the pointer again before pressing: a hover
            # checked once may bring up another item on that second move.
            raise Escalation(
                "STALE_PAGE", "the screen cannot press without moving the pointer"
            )
        self.pointer_at = None
        if self._in_place_takes_generation:
            press(*point, expected_generation=doc[1])
        else:
            press(*point)

    def _send_move(self, point: tuple[int, int], doc: tuple[str, int]) -> None:
        """Move the pointer to ``point`` on document ``doc``; see :meth:`_send_click`."""
        self.pointer_at = None
        if self._move_takes_generation:
            self.screen.move(*point, expected_generation=doc[1])  # type: ignore[call-arg]
        else:
            self.screen.move(*point)
        self.pointer_at = point

    def settle(self) -> None:
        """Wait until two screenshots in a row are the same, of one document.

        A screen still changing after ``settle_polls`` waits escalates
        ``UNSETTLED``: nothing is read from or clicked on a moving screen.
        """

        def look() -> tuple[str, tuple[str, int], bool]:
            # Off the bound origin, before or after a capture, halts
            # CROSS_ORIGIN: no foreign screen is captured twice and called
            # settled. A page change during a capture or between two (a
            # click that navigates) is not settled yet: keep waiting.
            doc = self.require_document()
            digest = hashlib.sha256(self.screen.screenshot()).hexdigest()
            after = self.require_document()
            return digest, doc, after == doc

        last = look()
        for _ in range(self.settle_polls):
            self.screen.wait(self.settle_s)
            now = look()
            if now[2] and now == last:
                return
            last = now
        raise Escalation("UNSETTLED", "the screen did not stop changing")

    # -- dialogs ------------------------------------------------------------
    def _dialog_words(self, png: bytes) -> list[Any] | None:
        panel = dialog_panel(png, corner_luma=self.corner_luma)
        if panel is None:
            return None
        words = []
        for word in self._words(png):
            if not _inside(word, panel):
                continue
            for piece in self._split_controls(png, word):
                if not getattr(piece, "interactive", False) and inside_control(
                    png, piece
                ):
                    piece = ocr_word(
                        type(piece), **{**piece.__dict__, "interactive": True}
                    )
                words.append(piece)
        return words

    def _split_controls(self, png: bytes, word: Any) -> list[Any]:
        """Cut one OCR box that covers several controls into one box each."""
        from PIL import Image

        pieces = control_pieces(png, word)
        if len(pieces) < 2:
            return [word]
        pad = max(2, word.height // 2)
        out = []
        with Image.open(io.BytesIO(png)) as img:
            for x0, x1 in pieces:
                left, top = max(0, x0 - pad), max(0, word.y - pad)
                buf = io.BytesIO()
                img.crop((left, top, x1 + pad, word.y + word.height + pad)).save(
                    buf, format="PNG"
                )
                text = " ".join(w.text for w in self.ocr_fn(buf.getvalue()))
                if text.strip():
                    out.append(
                        ocr_word(
                            type(word),
                            text=text.strip(),
                            x=x0,
                            y=word.y,
                            width=x1 - x0,
                            height=word.height,
                            confidence=word.confidence,
                            interactive=True,
                        )
                    )
        return out or [word]

    def probe_modal(self) -> ModalSnapshot | None:
        # An approval is replaced by each probe, never carried past one.
        self._probed, self._probed_key = None, None
        # A dialog off the authorized origin is never read.
        self.require_origin()
        snap = self._read_dialog(self.screenshot())
        if snap is not None:
            self._probed, self._probed_key = snap, _dialog_key(snap)
        return snap

    def _read_dialog(self, png: bytes) -> ModalSnapshot | None:
        from openadapt_flow.cloud_prepare_bridge import ZeroPhiViolationError
        from openadapt_flow.pixel_prepare_card import extract_pixel_prepare_card

        words = self._dialog_words(png)
        if words is None:
            return None
        try:
            card = extract_pixel_prepare_card(
                before_png=None,
                after_png=png,
                portal_origin=self.catalog.portal_origin,
                field_label="Dialog Choice",
                ocr_fn=lambda _png: card_ocr_words(words),
            )
        except ZeroPhiViolationError:
            # A value on the dialog could not be redacted: stop and ask.
            raise Escalation("UNSEEN_MODAL", "dialog text cannot be redacted") from None
        options = card["unresolved_slots"][0]["allowed_enum_options"]
        return ModalSnapshot(words=list(words), options=list(options))

    def choose_modal_option(self, option: str) -> None:
        """Click ``option`` on the dialog :meth:`probe_modal` just read.

        The dialog is read again first. Its prompt and every control label,
        compared as read before any redaction, must be the ones the branch
        table approved (``DIALOG_CHANGED``), and exactly one control may
        carry the label (``OPTION_AMBIGUOUS``). The pointer is brought to
        it first, pressing nothing, and the control pressed in place only
        once a capture taken after it came still shows the approved dialog
        with ``option`` the one control under the pointer: a label that
        swapped or went as the pointer came halts ``STALE_PAGE``, nothing
        pressed, as does a screen that cannot move the pointer alone or
        press without moving it.
        """
        self.require_origin()
        approved, self._probed = self._probed, None
        approved_key, self._probed_key = self._probed_key, None
        # An approved answer is for the dialog as taught, not for one that
        # now shows an error.
        if self.error_banner_visible():
            self.rejections += 1
            raise Escalation("ERROR_BANNER", "an error message is on screen")
        if approved is None or option not in approved.options:
            raise Escalation("OPTION_MISSING", "no approved dialog to answer")
        doc = self.require_document()
        now = self._read_dialog(self.screenshot())
        if now is None:
            raise Escalation("OPTION_MISSING", "the dialog closed")
        if _dialog_key(now) != approved_key or now.options != approved.options:
            raise Escalation("DIALOG_CHANGED", "the dialog is not the approved one")
        controls = [
            w
            for w in now.words
            if getattr(w, "interactive", False) and _spaced(w.text) == _spaced(option)
        ]
        if len(controls) != 1:
            code = "OPTION_AMBIGUOUS" if controls else "OPTION_MISSING"
            raise Escalation(code, "approved option is not one control on screen")
        self.require_same_document(doc, "the dialog's page changed")
        if not self._can_move() or not callable(
            getattr(self.screen, "click_in_place", None)
        ):
            raise Escalation(
                "STALE_PAGE", "the screen cannot check a control before pressing it"
            )
        point = _center(controls[0])
        self._send_move(point, doc)
        self.settle()
        self.require_same_document(doc, "the dialog's page changed under the pointer")
        png = self._capture_of(doc)
        # An error the pointer's arrival brought up, on the capture the
        # press is checked on: the answer is for the dialog as taught.
        if self._error_in(png):
            self.rejections += 1
            raise Escalation("ERROR_BANNER", "an error message is on screen")
        hovered = self._read_dialog(png)
        if (
            hovered is None
            or _dialog_key(hovered) != approved_key
            or hovered.options != approved.options
        ):
            raise Escalation("STALE_PAGE", "the dialog changed as the pointer came")
        under = [
            w
            for w in hovered.words
            if getattr(w, "interactive", False)
            and w.x <= point[0] < w.x + w.width
            and w.y <= point[1] < w.y + w.height
        ]
        if len(under) != 1 or _spaced(under[0].text) != _spaced(option):
            raise Escalation(
                "STALE_PAGE", "the approved option is no longer under the pointer"
            )
        self.require_same_document(doc, "the dialog's page changed")
        self._send_press_in_place(point, doc)
        self.settle()

    def clear_interrupts(self) -> int:
        return clear_interrupts(
            probe=self.probe_modal,
            choose=self.choose_modal_option,
            state=self.interrupts,
        )

    def error_banner_visible(self) -> bool:
        """True when the catalog's error message is on screen.

        The constructor refused any selector other than ``text:`` or
        ``region:``, so this check is never skipped.
        """
        return self._error_in(self.screenshot())

    def _error_in(self, png: bytes) -> bool:
        """True when capture ``png`` shows the catalog's error message."""
        parsed = _parse_selector(self.catalog.error_selector)
        words = [w for w in self._words(png) if _inside(w, parsed.region)]
        if parsed.kind == "text":
            want = _compact(parsed.label)
            return any(_compact(w.text) == want for w in words)
        return bool(words)

    def _step(self, action: Callable[[], Any], *, settle: bool = False) -> Any:
        def run() -> Any:
            # Act only on the authorized origin, on a screen with no error.
            self.require_origin()
            if self.error_banner_visible():
                self.rejections += 1
                raise Escalation("ERROR_BANNER", "an error message is on screen")
            result = action()
            if settle:
                self.settle()
                self.require_origin()
            return result

        # Before any dialog is probed, not just before the action.
        self.require_origin()
        return step_with_interrupts(
            run,
            probe=self.probe_modal,
            choose=self.choose_modal_option,
            state=self.interrupts,
        )

    def _focus_anchor(self, anchor_id: str) -> None:
        """Click a field where the capture it was found on showed it, to
        type into it: an empty field reads flat, nothing to check the
        pointer's arrival by (:meth:`_click_anchor`), so the click is sent
        in one, only while the screen still shows the document that capture
        was taken of (``NAVIGATED``, ``CROSS_ORIGIN`` off the bound origin,
        before any click)."""
        point, doc = self._anchor_point(anchor_id, 0)
        self.require_same_document(doc, "the screen changed page during OCR")
        self._send_click(point, doc)

    def _click_anchor(
        self,
        anchor_id: str,
        index: int = 0,
        expected_generation: int | None = None,
        check: Callable[[bytes], None] | None = None,
    ) -> None:
        """Click an anchor where the capture it was found on showed it.

        The pointer is brought there first, pressing nothing, and the
        control pressed in place only once a capture taken after it came
        still reads there as before (:meth:`_still_reads`): one that moved
        aside, went or changed as the pointer came, uncovering another
        control, halts ``STALE_PAGE`` with nothing pressed, as does a screen
        that cannot move the pointer alone or press without moving it. Input
        is sent only while the screen still shows the document that capture
        was taken of: a page change during OCR halts ``NAVIGATED``
        (``CROSS_ORIGIN`` off the bound origin) first. A text label on more
        than one control halts ``ANCHOR_AMBIGUOUS``. ``expected_generation``:
        the document the caller meant the click for; a capture of any other
        is sent nothing. ``check``: called with the capture the point is
        found on, before anything is sent, and again with the capture taken
        once the pointer is there, and on the last capture before the
        press, the one the point is read on last; it halts when any is not
        the screen the caller meant to click (a list or a header that reads
        otherwise).
        """
        if not self._can_move() or not callable(
            getattr(self.screen, "click_in_place", None)
        ):
            raise Escalation(
                "STALE_PAGE", "the screen cannot check a control before pressing it"
            )
        shot = self._capture()
        if expected_generation is not None and shot[1][1] != expected_generation:
            return
        if check is not None:
            check(shot[0])
        point, doc = self._anchor_point(anchor_id, index, shot)
        read = self._press_read(anchor_id, index, shot[0], point)
        self.require_same_document(doc, "the screen changed page during OCR")
        self._send_move(point, doc)
        self.settle()
        self.require_same_document(doc, "the screen changed page under the pointer")
        hovered = self._capture_of(doc)
        self._still_reads(anchor_id, index, hovered, point, read)
        if check is not None:
            # The capture with the pointer there must still be the screen
            # meant: a hover that changes another row is another list.
            check(hovered)
            # That read takes a while: what is under the pointer, and the
            # screen as meant (its list and header), are read again last,
            # right before the press, both off one capture taken once it
            # was done: a button that came over the row, or a header turned
            # meanwhile, takes no press.
            final = self._capture_of(doc)
            self._still_reads(anchor_id, index, final, point, read)
            check(final)
        self.require_same_document(doc, "the screen changed page under it")
        self._send_press_in_place(point, doc)

    def _capture_of(self, doc: tuple[str, int]) -> bytes:
        """A screenshot of document ``doc``; ``NAVIGATED`` for one of any
        other (``CROSS_ORIGIN`` off the bound origin)."""
        png, now = self._capture()
        if now != doc:
            raise Escalation("NAVIGATED", "the screen changed page under the pointer")
        return png

    def _can_move(self) -> bool:
        """Whether the screen can move the pointer alone.

        A class declared a PixelScreen that leaves out ``move`` inherits the
        protocol's empty one, which moves nothing.
        """
        return callable(getattr(self.screen, "move", None)) and (
            getattr(type(self.screen), "move", None) is not PixelScreen.move
        )

    def _press_read(
        self, anchor_id: str, index: int, png: bytes, at: tuple[int, int]
    ) -> _RegionRead | str:
        """What the anchor reads at its press point ``at`` on capture
        ``png``: a region's words and what is at the point
        (:func:`_region_read`), else the text of the word ``at`` is on."""
        region = _region_read(self, anchor_id, png, at)
        if region is not None:
            return region
        return self._anchor_read(anchor_id, index, png)[1]

    def _still_reads(
        self,
        anchor_id: str,
        index: int,
        png: bytes,
        at: tuple[int, int],
        read: _RegionRead | str,
    ) -> None:
        """``STALE_PAGE`` unless the anchor reads on capture ``png`` as it
        did (``read``, :meth:`_press_read`) before the pointer came to
        ``at``: a region as before, the word nearest the point included (a
        control the hover moved aside leaves another, or none, there), else
        the same word, its box (a hover may restyle it by a pixel) still
        holding the point, and a row's every word as before (a hover that
        turns "Note Alpha" into "Note Beta" leaves "Note" under it)."""
        if not isinstance(read, str):
            now = _region_read(self, anchor_id, png, at)
            if now is not None and _same_press_read(read, now):
                return
        else:
            try:
                w, text = self._anchor_read(anchor_id, index, png)
            except Escalation:
                w = text = None
            if (
                w is not None
                and text == read
                and w.x <= at[0] < w.x + w.width
                and w.y <= at[1] < w.y + w.height
            ):
                return
        raise Escalation("STALE_PAGE", "the control moved from under the pointer")

    def _point_at_anchor(self, anchor_id: str) -> None:
        """Move the pointer onto an anchor, found as :meth:`_click_anchor`
        finds it, pressing nothing."""
        point, doc = self._anchor_point(anchor_id, 0)
        self.require_same_document(doc, "the screen changed page during OCR")
        self._send_move(point, doc)

    def _anchor_point(
        self,
        anchor_id: str,
        index: int,
        shot: tuple[bytes, tuple[str, int]] | None = None,
    ) -> tuple[tuple[int, int], tuple[str, int]]:
        """Where an anchor shows (on capture ``shot``, as :meth:`_capture`
        returns it, else a new one), and the document that capture showed,
        taken with it: a page changed after the capture is never the one
        input goes to. A region needs no capture: the document is the one
        shown now."""
        sel = _parse_selector(self.catalog.spec(anchor_id).selector)
        if sel.kind == "region" and sel.region is not None:
            doc = shot[1] if shot is not None else self.require_document()
            x, y, w, h = sel.region
            return (x + w // 2, y + h // 2), doc
        png, doc = shot if shot is not None else self._capture()
        return _center(self._anchor_word(anchor_id, index, png)), doc

    def _anchor_word(self, anchor_id: str, index: int, png: bytes) -> Any:
        """The word a label anchor is clicked on, on capture ``png``: its
        one label, or the first word of row ``index``."""
        return self._anchor_read(anchor_id, index, png)[0]

    def _anchor_read(self, anchor_id: str, index: int, png: bytes) -> tuple[Any, str]:
        """:meth:`_anchor_word`, and what the anchor reads on ``png``: the
        label, or every word of row ``index``, not only the one clicked."""
        sel = _parse_selector(self.catalog.spec(anchor_id).selector)
        found = self._find(anchor_id, png)
        if sel.kind in ("rows", "table"):
            rows = _rows(found)
            if sel.kind == "table":
                rows = rows[1:]
            if not 0 <= index < len(rows):
                raise Escalation("UNKNOWN_ANCHOR", "row is not on screen")
            row = rows[index]
            # Case kept: a row whose "aB12" turns "Ab12" is another record.
            return row[0], _spacing(" ".join(w.text for w in row))
        if not found:
            raise Escalation("UNKNOWN_ANCHOR", "control is not on screen")
        if len(found) > 1:
            raise Escalation("ANCHOR_AMBIGUOUS", "the label is on several controls")
        return found[0], _spaced(found[0].text)

    # -- kernel API ---------------------------------------------------------
    def fill(self, anchor_id: str, text: str) -> None:
        def run() -> None:
            # Type only into the document the field was clicked in: a page
            # change before the focus click, from it, or before typing halts
            # before a key is sent, and one during typing halts after.
            doc = self.require_document()
            self.settle()
            self.require_same_document(doc, "the page changed before the focus click")
            self._focus_anchor(anchor_id)
            self.settle()
            self.require_same_document(doc, "the focus click opened another page")
            self._send_press("ControlOrMeta+A", doc)
            self.require_same_document(doc, "the page changed before typing")
            self._send_text(str(text), doc)
            self.require_same_document(doc, "the page changed while typing")

        self._step(run, settle=True)

    def click(self, anchor_id: str) -> None:
        self._step(lambda: self._click_anchor(anchor_id), settle=True)

    def click_row(self, anchor_id: str, index: int) -> None:
        self._step(lambda: self._click_anchor(anchor_id, int(index)), settle=True)

    def read_text(self, anchor_id: str) -> str:
        return self._step(lambda: self._anchor_text(anchor_id))

    def is_visible(self, anchor_id: str) -> bool:
        return self._step(lambda: bool(self._find(anchor_id)))

    def read_table(self, anchor_id: str) -> list[dict[str, str]]:
        def read() -> list[dict[str, str]]:
            rows = _rows(self._find(anchor_id))
            if not rows:
                return []
            heads = rows[0]
            out = []
            for row in rows[1:]:
                cells = {h.text: [] for h in heads}
                for word in row:
                    cx = _center(word)[0]
                    col = heads[0]
                    for head in heads:
                        if head.x - head.height <= cx:
                            col = head
                    cells[col.text].append(word.text)
                out.append({k: " ".join(v) for k, v in cells.items()})
            return out

        return self._step(read)

    def date(self, text: str) -> DateParam:
        try:
            return DateParam.parse(text)
        except ValueError:
            raise Escalation("BAD_DATE", "screen value is not MM/DD/YYYY") from None

    def escalate(self, code: str) -> None:
        raise Escalation(str(code))

    def collect_paginated(
        self,
        *,
        item_anchor: str,
        next_anchor: str,
        copy_anchor: str,
        body_anchor: str,
        identity_anchor: str,
        fields: Mapping[str, str],
        identity: Mapping[str, str],
        empty_anchor: str | None = None,
        skip_statuses: Sequence[str] = ("in error",),
    ) -> list[dict[str, str]]:
        pager = _PixelPager(
            self,
            item_anchor=item_anchor,
            next_anchor=next_anchor,
            copy_anchor=copy_anchor,
            body_anchor=body_anchor,
            identity_anchor=identity_anchor,
            empty_anchor=empty_anchor,
            fields=dict(fields),
        )
        self.clear_interrupts()
        return collect_paginated(
            pager,
            identity=identity,
            skip_statuses=skip_statuses,
            settle_s=self.settle_s,
            ocr_spacing=True,
        )

    def collect_list_and_detail(
        self,
        *,
        item_anchor: str,
        next_anchor: str,
        next_disabled_anchor: str,
        identity_anchor: str,
        detail_identity_anchor: str,
        detail_ready_anchor: str,
        fields: Mapping[str, str],
        identity: Mapping[str, str],
        back_anchor: str | None = None,
        empty_anchor: str | None = None,
        skip_statuses: Sequence[str] = ("in error",),
        status_fields: Sequence[str] = ("status",),
    ) -> list[dict[str, str]]:
        pager = _PixelListDetailPager(
            self,
            item_anchor=item_anchor,
            next_anchor=next_anchor,
            next_disabled_anchor=next_disabled_anchor,
            identity_anchor=identity_anchor,
            detail_identity_anchor=detail_identity_anchor,
            detail_ready_anchor=detail_ready_anchor,
            back_anchor=back_anchor,
            empty_anchor=empty_anchor,
            fields=dict(fields),
        )
        self.clear_interrupts()
        return collect_list_and_detail(
            pager,
            identity=identity,
            skip_statuses=skip_statuses,
            status_fields=status_fields,
            settle_s=self.settle_s,
        )

    def settle_writes(self) -> bool:
        """No write can be sent from this kernel, so none is left pending."""
        return self.commits_sent == 0

    def row_acknowledged(self, values: Sequence[str]) -> bool:
        """Never: this kernel cannot see a write confirmed."""
        return False

    # -- session helpers (not exposed to programs) ---------------------------
    def goto(self, target: str, *, origin: str | None = None) -> None:
        """Open ``target`` on the authorized origin.

        The origin is pinned before the app is opened, never read back from
        wherever the screen lands: from an absolute ``target``, else from
        ``origin``, else the origin already bound. A relative ``target`` on
        an unbound kernel needs ``origin`` (``ValueError``). A target off the
        bound origin halts ``CROSS_ORIGIN`` without opening anything; a
        screen that lands elsewhere halts ``CROSS_ORIGIN`` after.
        """
        if origin is not None and _origin_of(origin) != origin:
            raise ValueError(f"origin must be scheme://host[:port]: {origin!r}")
        parts = urllib.parse.urlsplit(target)
        if parts.netloc and not parts.scheme:
            raise ValueError("a target naming a host needs a scheme")
        intended = _origin_of(target)
        if intended and origin and intended != origin:
            raise ValueError("target is not on the given origin")
        intended = intended or origin or self.bound_origin or ""
        if not intended:
            raise ValueError("a relative target needs origin= to pin the app")
        if self.bound_origin is None:
            self.bound_origin = intended
        elif intended != self.bound_origin:
            raise Escalation("CROSS_ORIGIN", "target is off the authorized origin")
        # Resolve once, against the bound origin, and open exactly that URL:
        # a relative target is never left for the screen to resolve against
        # some other base.
        resolved = urllib.parse.urljoin(self.bound_origin + "/", target)
        if _origin_of(resolved) != self.bound_origin:
            raise Escalation("CROSS_ORIGIN", "target is off the authorized origin")
        self.screen.open(resolved)
        self.require_origin()
        self.settle()
        self.require_origin()

    def screenshot(self) -> bytes:
        """A screenshot of one document on the authorized origin.

        The screen must show the same origin and document before and after
        the capture, so a redirect away and back during it halts
        ``NAVIGATED``.
        """
        return self._capture()[0]

    def _capture(self) -> tuple[bytes, tuple[str, int]]:
        """A screenshot, as :meth:`screenshot`, and the document it shows:
        input worked out from the capture goes only to that document, never
        to one the screen changed to after it was taken."""
        doc = self.require_document()
        shot = self.screen.screenshot()
        self.require_same_document(doc, "the screen changed page during a capture")
        return shot, doc

    def wait(self, seconds: float) -> None:
        self.screen.wait(seconds)


#: What a region anchor reads: all its words (spacing and case aside,
#: punctuation kept), the word nearest the press point, by its text and box
#: (None for an empty region), and what is at the point itself, tagged:
#: ``("word", (text, box))`` for a word whose box holds it (its edges
#: included, never a point beside it), else ``("patch", shape)`` for the
#: shape around it (:func:`_press_shape`), else ``("flat", None)``: no word and
#: no edge there, nothing to tell one control from another by.
_RegionRead = tuple[
    str,
    tuple[str, tuple[float, float, float, float]] | None,
    tuple[str, Any],
]

#: Where the pointer was brought onto a control: the point, the document,
#: and what the anchor read there just before
#: (:meth:`PixelAnchorKernel._press_read`).
_Pointed = tuple[tuple[int, int], tuple[str, int], _RegionRead | str]

#: How far (pixels) a hover may restyle the word under the pointer before it
#: counts as moved.
_PRESS_WORD_SLACK = 4


def _spaced(text: str) -> str:
    """``text`` with its spacing and case aside, every other character kept:
    "1.25" never reads as "125"."""
    return " ".join(str(text).split()).casefold()


#: Half the side (pixels) of the patch around the press point whose edges
#: show an unlabeled control's shape.
_PRESS_PATCH = 12

#: The brightness step (0-255) between neighboring pixels that is an edge.
_PRESS_EDGE_STEP = 24

#: How alike (cosine, 0-1) each gradient of two patches must be, at their
#: best alignment, for the two to show the same control.
_PRESS_GRADIENT_MATCH = 0.95

#: How much (0-1) of each patch's squared gradient (its edge energy) an
#: alignment must keep for the two to be compared there.
_PRESS_KEPT = 0.6


def _press_shape(png: bytes, at: tuple[int, int]) -> Any | None:
    """The signed brightness gradients across (``gx``) and down (``gy``)
    the patch around the press point ``at``: the outline and icon of a
    control OCR reads no word on. A hover that only tints its background
    scales them; one that moves it aside, uncovering another control, or
    changes its icon (a circled + to a circled -, whose middle bar has no
    gradient across), does not. None for a patch with no edge (or a capture
    that is no PNG): no shape to check by."""
    import numpy as np

    if not bytes(png).startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    gray = _gray(png).astype(float)
    x, y = at
    patch = gray[
        max(0, y - _PRESS_PATCH) : max(0, y + _PRESS_PATCH + 1),
        max(0, x - _PRESS_PATCH) : max(0, x + _PRESS_PATCH + 1),
    ]
    if patch.shape[0] < 3 or patch.shape[1] < 3:
        return None
    gx = np.diff(patch, axis=1)[:-1, :]
    gy = np.diff(patch, axis=0)[:, :-1]
    if max(np.abs(gx).max(), np.abs(gy).max()) < _PRESS_EDGE_STEP:
        return None
    return gx, gy


def _same_press_shape(before: Any | None, now: Any | None) -> bool:
    """Whether two patches (:func:`_press_shape`) show the same shape: at
    some alignment within a pixel (a hover may restyle a control by one),
    their gradients across alike and their gradients down alike, each
    compared on its own, over the whole patch and over each patch's core
    (the middle half, against the window of the other the alignment puts
    there), so a bold outline never outweighs a thin icon inside it and
    ``_same_press_shape(a, b)`` is ``_same_press_shape(b, a)``. No
    alignment that cuts off more than 40% of either patch's squared
    gradient, across and down together, is compared (a line at one side of
    the patch, against another at the other), whatever the size of each
    step. Then a gradient with no edge in either matches; one with an edge
    in only one does not, nor one of which the alignment cuts off more than
    40% of its own squared gradient. A patch with no shape never matches."""
    import numpy as np

    if before is None or now is None or before[0].shape != now[0].shape:
        return False
    h, w = before[0].shape
    core = h // 4, w // 4

    def energy(a: Any) -> float:
        return float((a * a).sum())

    def alike(a: Any, b: Any, whole_a: Any, whole_b: Any) -> bool:
        # a, b: the parts of whole_a, whole_b the alignment overlaps.
        edged = (
            np.abs(whole_a).max() >= _PRESS_EDGE_STEP,
            np.abs(whole_b).max() >= _PRESS_EDGE_STEP,
        )
        if not any(edged):
            return True
        if not all(edged):
            return False
        ea, eb = energy(a), energy(b)
        if ea < _PRESS_KEPT * energy(whole_a) or eb < _PRESS_KEPT * energy(whole_b):
            return False
        return float((a * b).sum()) / float(np.sqrt(ea * eb)) >= _PRESS_GRADIENT_MATCH

    def kept(crop: Any, whole: Any) -> bool:
        # Of a patch's squared gradient across and down together, how much
        # the alignment keeps.
        return sum(map(energy, crop)) >= _PRESS_KEPT * sum(map(energy, whole))

    def pair(lo: int, hi: int, d: int, n: int) -> tuple[slice, slice]:
        # Rows (or columns) lo..hi of before, against those d before them
        # in now, within both.
        lo, hi = max(lo, d, 0), min(hi, n + d, n)
        return slice(lo, hi), slice(lo - d, hi - d)

    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            ours_y, theirs_y = pair(0, h, dy, h)
            ours_x, theirs_x = pair(0, w, dx, w)
            # Each core against the window of the other aligned with it:
            # before's shifted by (dy, dx) into now, now's back into before.
            my = pair(core[0], h - core[0], dy, h)
            mx = pair(core[1], w - core[1], dx, w)
            ny = pair(core[0], h - core[0], -dy, h)
            nx = pair(core[1], w - core[1], -dx, w)
            if not kept([g[ours_y, ours_x] for g in before], before) or not kept(
                [g[theirs_y, theirs_x] for g in now], now
            ):
                continue
            if all(
                alike(b[ours_y, ours_x], n[theirs_y, theirs_x], b, n)
                and alike(
                    b[my[0], mx[0]], n[my[1], mx[1]], b[my[0], mx[0]], n[my[1], mx[1]]
                )
                and alike(
                    n[ny[0], nx[0]], b[ny[1], nx[1]], n[ny[0], nx[0]], b[ny[1], nx[1]]
                )
                for b, n in zip(before, now)
            ):
                return True
    return False


def _same_press_read(before: _RegionRead, now: _RegionRead) -> bool:
    """Whether a region reads now as it did before the pointer came: the
    same words, the same word, in the same place, nearest the point, and
    the same thing at the point: the same word holding it, or the same
    shape around it. A flat point (no word, no edge) never matches: a
    control moved off it, or another put there, may look the same."""
    if before[0] != now[0] or (before[1] is None) != (now[1] is None):
        return False

    def same_word(a: Any, b: Any) -> bool:
        return a[0] == b[0] and all(
            abs(p - q) <= _PRESS_WORD_SLACK for p, q in zip(a[1], b[1])
        )

    if before[1] is not None and not same_word(before[1], now[1]):
        return False
    (kind, at), (kind_now, at_now) = before[2], now[2]
    if kind != kind_now or kind == "flat":
        return False
    if kind == "word":
        return same_word(at, at_now)
    return _same_press_shape(at, at_now)


def _region_read(
    kernel: Any, anchor_id: str, png: bytes, at: tuple[int, int]
) -> _RegionRead | None:
    """What a region anchor reads, around the press point ``at`` (see
    :data:`_RegionRead`); None for any other anchor, found by its
    label."""
    sel = _parse_selector(kernel.catalog.spec(anchor_id).selector)
    if sel.kind != "region":
        return None
    words = kernel._find(anchor_id, png)
    text = _spaced(" ".join(w.text for w in words))

    def gap(w: Any) -> float:
        # Distance from the point to the word's box: 0 inside it. A word
        # ``width`` wide at ``x`` covers pixels x .. x + width - 1.
        dx = max(w.x - at[0], 0, at[0] - (w.x + w.width - 1))
        dy = max(w.y - at[1], 0, at[1] - (w.y + w.height - 1))
        return float(dx * dx + dy * dy)

    nearest = None
    point: tuple[str, Any] = ("flat", None)
    if words:
        near = min(words, key=gap)
        box = (float(near.x), float(near.y), float(near.width), float(near.height))
        nearest = (_spaced(near.text), box)
        if gap(near) == 0:
            point = ("word", nearest)
    if point[0] != "word":
        shape = _press_shape(png, at)
        if shape is not None:
            point = ("patch", shape)
    return text, nearest, point


class _PixelPager:
    def __init__(self, kernel: PixelAnchorKernel, **anchors: Any) -> None:
        self.k = kernel
        self.a = anchors
        #: Where the item's copy control was last read by its label, as
        #: ``(left, top, right, bottom)``; None before it is.
        self._copy_box: tuple[int, int, int, int] | None = None
        #: Where :meth:`point_at_copy` left the pointer on Copy, the document
        #: it was on, and what a region anchor read before (:meth:`_point_at`):
        #: Copy is pressed there, nowhere else.
        self._copy_point: _Pointed | None = None
        self._next_point: _Pointed | None = None

    def _identity(self, anchor_id: str) -> str:
        labels = self.k.catalog.spec(anchor_id).identity_labels
        return ocr_word_breaks(self.k._anchor_text(anchor_id), labels)

    def identity_text(self) -> str:
        return self._identity(self.a["identity_anchor"])

    def empty_shown(self) -> bool:
        empty = self.a.get("empty_anchor")
        return bool(empty) and bool(self.k._find(empty))

    def is_empty(self) -> bool:
        return self.empty_shown() or not self.has_item()

    def has_item(self) -> bool:
        """Whether a word shows in the item's region, the empty marker's
        words apart (a marker read inside the region is no item)."""
        return self._item_on(self.k.screenshot())

    def _item_on(self, png: bytes) -> bool:
        """Whether an item shows on capture ``png``: a word in the item's
        region, or for a table a row of words under its column headers,
        which are no item (as :meth:`_PixelListDetailPager.item_count`
        counts), the empty marker's words apart."""
        empty = self.a.get("empty_anchor")
        anchor = self.a["item_anchor"]
        marker = self.k._find(empty, png) if empty else []
        words = [
            w for w in self.k._find(anchor, png) if not any(w is m for m in marker)
        ]
        if _parse_selector(self.k.catalog.spec(anchor).selector).kind == "table":
            return len(_rows(words)) > 1
        return bool(words)

    def empty_without_items(self) -> bool:
        """Whether the empty marker shows and no item does, both on one
        capture: a row on the frame the marker was read on and gone on the
        next, still loading, never reads as an empty list."""
        empty = self.a.get("empty_anchor")
        if not empty:
            return False
        png = self.k.screenshot()
        return bool(self.k._find(empty, png)) and not self._item_on(png)

    def page_digest(self) -> str:
        """Digest of the item's region, its copy control's words apart.

        The words in the item's region but the copy control's make the
        stable part; the copy control's words, when it shows, the part
        compared only between two reads that both show it
        (:func:`~openadapt.demo_synthesis.page_digest_of`). A copy control
        that comes and goes (shown on hover, or gone once clicked) changes
        nothing, while one shown throughout whose label changes ("Copy note
        1" to "Copy note 2"), there or where it was read before, is
        another item. Each field and the body, read from the same capture
        (the copy control's words apart), count too, set apart from the
        item's region or not: a Next that turns only a status shown beside
        the item ("In Error" to "Final") brings up another page.
        """
        png = self.k.screenshot()
        copy = self._copy_words(png)

        def text_of(words: list[Any]) -> list[str]:
            kept = [w for w in words if not any(w is c for c in copy)]
            return [" ".join(w.text for w in row) for row in _rows(kept)]

        anchors = [*self.a.get("fields", {}).values()]
        if self.a.get("body_anchor"):
            anchors.append(self.a["body_anchor"])
        stable = _ordered_digest(
            [
                json.dumps(text_of(self._item_words(png)), ensure_ascii=False),
                *(
                    json.dumps(text_of(self.k._find(a, png)), ensure_ascii=False)
                    for a in anchors
                ),
            ]
        )
        shown = (
            _ordered_digest([" ".join(w.text for w in row) for row in _rows(copy)])
            if copy
            else ""
        )
        return page_digest_of(stable, shown)

    def _copy_words(self, png: bytes) -> list[Any]:
        """The copy control's words: those reading as its label, and any
        others where this item's control was read before (its label
        changed, "Copy note 1" to "Copy note 2")."""
        copy_id = self.a.get("copy_anchor")
        if not copy_id:
            return []
        found = self.k._find(copy_id, png)
        region = _parse_selector(self.k.catalog.spec(copy_id).selector).region
        if found:
            self._copy_box = _label_extent(
                found, [w for w in self.k._words(png) if _inside(w, region)], region
            )
        if self._copy_box is None:
            return found
        left, top, right, bottom = self._copy_box
        there = [
            w
            for w in self.k._words(png)
            if _inside(w, region)
            and _inside(w, (left, top, right - left, bottom - top))
            and not any(w is f for f in found)
        ]
        return [*found, *there]

    def _item_words(self, png: bytes) -> list[Any]:
        """The OCR words in the item's region, but the copy control's."""
        copy = self._copy_words(png)
        return [
            w
            for w in self.k._find(self.a["item_anchor"], png)
            if not any(w is c for c in copy)
        ]

    def read_fields(self) -> dict[str, str]:
        # Every field from one capture, so all of them show the same moment.
        png = self.k.screenshot()
        return {
            name: self.k._anchor_text(a, png) for name, a in self.a["fields"].items()
        }

    def visible_body(self) -> str:
        return self.k._anchor_text(self.a["body_anchor"])

    def read_page_snapshot(self) -> tuple[str, dict[str, str], str, str, str]:
        """Identity, fields, body and item text OCR'd from one capture.

        The item text is every word in the item's region but the copy
        control's, so an "Item 1 of 2" label there tells two notes alike in
        fields and body apart, while a copy control that comes and goes
        changes nothing.
        """
        png = self.k.screenshot()
        identity_id = self.a["identity_anchor"]
        labels = self.k.catalog.spec(identity_id).identity_labels
        identity = ocr_word_breaks(self.k._anchor_text(identity_id, png), labels)
        fields = {
            name: self.k._anchor_text(a, png) for name, a in self.a["fields"].items()
        }
        body = self.k._anchor_text(self.a["body_anchor"], png)
        rows = _rows(self._item_words(png))
        item_text = " ".join(" ".join(w.text for w in row) for row in rows)
        digest = item_digest_of(fields, body, item_text)
        return identity, fields, body, digest, item_text

    def _can_move(self) -> bool:
        return self.k._can_move()

    def point_at_copy(self) -> None:
        """Move the pointer onto Copy, pressing nothing.

        The caller reads the screen again (the identity, the item and the
        copy label) before :meth:`copy_body` presses Copy where the pointer
        rests: a screen that brings up another note as the pointer arrives
        is caught before anything is pressed. A screen that cannot move the
        pointer alone halts ``STALE_PAGE``: its click would bring the pointer
        and press Copy in one, unchecked.
        """
        if not self._can_move():
            raise Escalation(
                "STALE_PAGE", "the screen cannot point at Copy before pressing it"
            )
        self._copy_point = None
        self._copy_point = self._point_at(self.a["copy_anchor"])

    def _region_read(
        self, anchor_id: str, png: bytes, at: tuple[int, int]
    ) -> _RegionRead | None:
        """:func:`_region_read`, on this pager's kernel."""
        return _region_read(self.k, anchor_id, png, at)

    def _point_at(self, anchor_id: str) -> _Pointed:
        """Move the pointer onto an anchor, pressing nothing: where it
        rests, the document it rests on, and what a region anchor read
        just before."""

        def point() -> _Pointed:
            shot = self.k._capture()
            at, doc = self.k._anchor_point(anchor_id, 0, shot)
            read = self.k._press_read(anchor_id, 0, shot[0], at)
            self.k.require_same_document(doc, "the screen changed page during OCR")
            self.k._send_move(at, doc)
            return at, doc, read

        return self.k._step(point, settle=True)

    def _press_at(
        self,
        anchor_id: str,
        pointed: _Pointed,
        enabled: Callable[[bytes], bool | None] | None = None,
    ) -> None:
        """Press where :meth:`_point_at` left the pointer, without moving
        it: the anchor must still read there, on the same document, with the
        pointer still there, and, with ``enabled`` (a state check on the
        capture, as :meth:`next_state` reads it), still show enabled (a Next
        that dims as the pointer comes), or this halts (``STALE_PAGE``,
        ``NAVIGATED``) with nothing pressed."""
        at, doc, read = pointed

        def press() -> None:
            png = self.k._capture_of(doc)
            self.k._still_reads(anchor_id, 0, png, at, read)
            if enabled is not None and enabled(png) is not True:
                raise Escalation("STALE_PAGE", "the control shows disabled now")
            self.k.require_same_document(doc, "the screen changed page under it")
            self.k._send_press_in_place(at, doc)

        self.k._step(press, settle=True)

    def copy_body(self, sentinel: str) -> str:
        self.k.screen.clipboard_write(sentinel)
        anchor = self.a["copy_anchor"]
        pointed, self._copy_point = self._copy_point, None
        if pointed is None:
            # Never pointed at and checked: its hover may bring up another
            # item, copied as this one.
            raise Escalation("STALE_PAGE", "Copy was not pointed at before pressing")
        self._press_at(anchor, pointed)
        return self.k.screen.clipboard_read()

    def next_state(self) -> bool | None:
        return self._next_state_on(self.k.screenshot())

    def _next_state_on(self, png: bytes) -> bool | None:
        """:meth:`next_state` on capture ``png``: also asked once the
        pointer rests on Next, just before it is pressed."""
        found = self.k._find(self.a["next_anchor"], png)
        if not found:
            return None
        states = {ink_contrast(png, w) >= self.k.disabled_contrast for w in found}
        if len(states) > 1:
            # One Next looks disabled and another enabled: ending the list
            # on the first would silently drop the items after it.
            raise Escalation("STALE_PAGE", "Next shows both enabled and disabled")
        return states.pop()

    def point_at_next(self) -> None:
        """Move the pointer onto Next, without pressing it.

        The caller checks the item again before :meth:`advance` presses it,
        so a page that changes the item as the pointer arrives is caught. A
        screen that cannot move the pointer alone (no ``move``, or only the
        protocol's empty one) halts ``STALE_PAGE``: its click would bring the
        pointer and press Next in one, unchecked.
        """
        if not self._can_move():
            raise Escalation(
                "STALE_PAGE", "the screen cannot point at Next before pressing it"
            )
        self._next_point = None
        self._next_point = self._point_at(self.a["next_anchor"])

    def advance(self) -> None:
        # The next item's copy control is its own, read afresh.
        self._copy_box = None
        pointed, self._next_point = self._next_point, None
        if pointed is None:
            # No Next was found when the page was read: one shown since was
            # never pointed at and checked, and its hover may bring up an
            # item the press skips unread.
            if self.k._find(self.a["next_anchor"]):
                raise Escalation(
                    "STALE_PAGE", "Next showed after the page was read without it"
                )
            raise Escalation("UNKNOWN_ANCHOR", "control is not on screen")
        # Pressed where the pointer was brought onto Next and checked, and
        # only while Next still shows enabled there.
        self._press_at(self.a["next_anchor"], pointed, self._next_state_on)

    def wait(self, seconds: float) -> None:
        self.k.wait(seconds)


#: The key that goes back a page in a browser, by platform: ``Alt+Left``
#: goes nowhere on macOS, where ``Cmd+[`` does.
_BACK_KEYS = {"darwin": "Meta+BracketLeft", "other": "Alt+ArrowLeft"}


def _screen_platform(screen: Any) -> str | None:
    """The platform a screen says it shows (its ``platform``), as a key of
    :data:`_BACK_KEYS`; None when it says none."""
    said = getattr(screen, "platform", None)
    if not isinstance(said, str) or not said:
        return None
    return "darwin" if said.lower().startswith(("darwin", "mac")) else "other"


class _PixelListDetailPager(_PixelPager):
    def detail_identity_text(self) -> str:
        return self._identity(self.a["detail_identity_anchor"])

    def page_digest(self) -> str:
        """Digest of the list's rows alone: a detail pane left showing the
        item last opened ("Detail A" after Back) is no part of the list, so
        the place in it is kept, while another page's rows change it."""
        return self._digest_on(self.k.screenshot())

    def _digest_on(self, png: bytes) -> str:
        rows = _rows(self._item_words(png))
        return _ordered_digest([" ".join(w.text for w in row) for row in rows])

    def item_count(self) -> int:
        """The rows :meth:`open_item` can open: a table's first row holds its
        column headers, no item, as the kernel reads and clicks it."""
        return self._count_on(self.k.screenshot())

    def _count_on(self, png: bytes) -> int:
        anchor = self.a["item_anchor"]
        rows = len(_rows(self.k._find(anchor, png)))
        if _parse_selector(self.k.catalog.spec(anchor).selector).kind == "table":
            return max(0, rows - 1)
        return rows

    def list_snapshot(self) -> tuple[int, str]:
        """Row count and digest, both read off one capture."""
        png = self.k.screenshot()
        return self._count_on(png), self._digest_on(png)

    def open_item(
        self,
        index: int,
        digest: str | None = None,
        identity: Mapping[str, str] | None = None,
    ) -> None:
        """Click row ``index`` on a capture whose list reads as ``digest``
        (:meth:`page_digest`), taken after any dialog is answered, the row's
        point found on that same capture, and on the capture taken once the
        pointer is on the row: a list reordered meanwhile, or another row
        changed by the hover, halts ``STALE_PAGE``, nothing clicked. On every
        capture, the last one before the press too, the list's identity
        header must read as it did on the first, whole, and show
        ``identity``, the record the caller checked the list for, when
        given: one turned to another record, or only its record number
        turned ("ID 100" to "ID 200") under the name checked, before the
        pointer came, as it came or right before the press, halts
        ``WRONG_RECORD``, nothing clicked."""
        anchor = self.a["item_anchor"]
        meant = [digest]
        header = self.a.get("identity_anchor")
        first: list[str] = []

        def same_list(png: bytes) -> None:
            # With no digest given, the list as first read here is the one
            # meant: the capture once the pointer is on the row must match.
            now = self._digest_on(png)
            if meant[0] is None:
                meant[0] = now
            elif now != meant[0]:
                raise Escalation("STALE_PAGE", "list changed before the item opened")
            if not header:
                return
            labels = self.k.catalog.spec(header).identity_labels
            shown = ocr_word_breaks(self.k._anchor_text(header, png), labels)
            if not first:
                first.append(shown)
            if shown != first[0] or (
                identity and not _identity_matches(shown, identity)
            ):
                raise Escalation(
                    "WRONG_RECORD", "identity header changed as the pointer came"
                )

        self.k._step(
            lambda: self.k._click_anchor(anchor, int(index), check=same_list),
            settle=True,
        )

    def detail_ready(self) -> bool:
        return bool(self.k._find(self.a["detail_ready_anchor"]))

    def detail_digest_of(self, fields: Mapping[str, str]) -> str:
        return _ordered_digest([fields.get(name, "") for name in self.a["fields"]])

    def detail_digest(self) -> str:
        return self.detail_digest_of(self.read_detail())

    def read_detail(self) -> dict[str, str]:
        return self.read_fields()

    def read_detail_snapshot(self) -> tuple[str, dict[str, str]]:
        """The detail's identity header and fields, OCR'd from one capture."""
        png = self.k.screenshot()
        anchor = self.a["detail_identity_anchor"]
        labels = self.k.catalog.spec(anchor).identity_labels
        header = ocr_word_breaks(self.k._anchor_text(anchor, png), labels)
        fields = {
            name: self.k._anchor_text(a, png) for name, a in self.a["fields"].items()
        }
        return header, fields

    def back(self) -> None:
        """Back to the list: its Back control, else the screen's own Back
        (``back()``), else the Back keys of the platform the screen shows.
        One that says none (a remote or simulated Windows screen driven
        from a Mac) is sent ``Alt+Left`` first, and only from a Mac, the
        screen still on the document it showed and still reading as it did
        (:meth:`_screen_read`: one pixel that flickered meanwhile is no
        Back), ``Cmd+[`` after. Every Back is meant for the document the
        screen showed (``generation()``) when asked before anything else is
        looked at, and is sent only while it still shows it, asked again
        right before it is sent (:meth:`_back_on`): one left meanwhile has
        gone back, whatever the page it lands on reads."""
        screen = self.k.screen
        shown = self.k._generation()
        back = self.a.get("back_anchor")
        if back:
            self.k._step(lambda: self._click_back_on(shown, back), settle=True)
            return
        if callable(getattr(screen, "back", None)):
            self.k._step(lambda: self._back_on(shown), settle=True)
            return
        said = _screen_platform(screen)
        if said is not None:
            key = _BACK_KEYS[said]
            self.k._step(lambda: self._back_on(shown, key), settle=True)
            return
        before = self._screen_read()
        self.k._step(lambda: self._back_on(shown, _BACK_KEYS["other"]), settle=True)
        if sys.platform != "darwin" or self.k._generation() != shown:
            return
        same = self._screen_read() == before
        # Read again, then asked again: a document left while it was read
        # has gone back, whatever it reads.
        if same and self.k._generation() == shown:
            self.k._step(
                lambda: self._back_on(shown, _BACK_KEYS["darwin"]), settle=True
            )

    def _click_back_on(self, shown: int, anchor_id: str) -> None:
        """Click the Back control ``anchor_id`` only while the screen still
        shows document ``shown``, asked right before it is found and bound
        to the click (:meth:`_back_on`): a document left meanwhile has gone
        back, and is clicked nowhere."""
        if self.k._generation() != shown:
            return
        self.k._click_anchor(anchor_id, expected_generation=shown)

    def _back_on(self, shown: int, key: str | None = None) -> None:
        """Go back (the screen's ``back()``, or Back ``key`` pressed) only
        while the screen still shows document ``shown`` (its
        ``generation()``), asked right before it is sent, after every look
        the step takes first (an error message, a dialog): a document left
        meanwhile has gone back, and is sent nothing. A screen whose
        ``back`` or ``press`` takes ``expected_generation``
        (:class:`PlaywrightPixelScreen`) gets it, to check as late as it
        can."""
        screen = self.k.screen
        if self.k._generation() != shown:
            return
        name = "back" if key is None else "press"
        send = getattr(screen, name)
        args = () if key is None else (key,)
        if _takes_generation(screen, name):
            send(*args, expected_generation=shown)
        else:
            send(*args)

    def _screen_read(self) -> str:
        """Digest of the words the whole screen reads, row by row: what a
        person tells one page from another by, never a pixel of it."""
        rows = _rows(self.k._words(self.k.screenshot()))
        return _ordered_digest([" ".join(w.text for w in row) for row in rows])

    def next_state(self) -> bool | None:
        return self._next_state_on(self.k.screenshot())

    def _next_state_on(self, png: bytes) -> bool | None:
        if self.k._find(self.a["next_anchor"], png):
            return True
        if self.k._find(self.a["next_disabled_anchor"], png):
            return False
        return None
