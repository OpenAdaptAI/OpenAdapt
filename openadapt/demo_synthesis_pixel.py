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

Errors: a pixel catalog's ``error_selector`` must be a ``text:`` or
``region:`` selector (a ``region:`` counts any text inside it as an error).
A catalog whose error message the kernel cannot read is refused, rather than
run with the error check skipped.

Writes: the kernel cannot see whether the app accepted a write, so it refuses
a catalog with any control marked ``commits``. It runs reading programs only.

Origin: the screen reports the origin of the app it shows (``origin()``).
The kernel is bound to one origin, given up front or pinned by the first
:meth:`PixelAnchorKernel.goto`, and halts with ``CROSS_ORIGIN`` before acting,
reading a dialog or taking a screenshot anywhere else.

OCR line text often drops the spaces between words, so labels are compared on
letters and digits alone, and identity headers get a space back wherever
letters run into digits.
"""

from __future__ import annotations

import hashlib
import io
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from openadapt.demo_synthesis import (
    AnchorCatalog,
    DateParam,
    Escalation,
    InterruptState,
    ModalSnapshot,
    clear_interrupts,
    collect_list_and_detail,
    collect_paginated,
    step_with_interrupts,
)


class PixelScreen(Protocol):
    """Everything the pixel kernel may do to the app."""

    def screenshot(self) -> bytes: ...

    def click(self, x: int, y: int) -> None: ...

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


def _compact(text: str) -> str:
    return re.sub(r"[\W_]+", "", str(text).casefold())


def ocr_word_breaks(text: str) -> str:
    """Put back the space OCR drops where letters run into digits.

    "MRN4471029" becomes "MRN 4471029", so an identity check that needs whole
    words still finds the MRN. Digits are never split from digits.
    """
    return re.sub(r"(?<=[^\W\d_])(?=\d)|(?<=\d)(?=[^\W\d_])", " ", text)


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


def _parse_selector(selector: str) -> _Selector:
    kind, _, rest = selector.partition(":")
    ink = ""
    if kind == "text" and rest.endswith(("#enabled", "#disabled")):
        rest, _, ink = rest.rpartition("#")
    region = None
    label = rest
    if kind == "text" and "@" in rest:
        label, _, box = rest.rpartition("@")
        region = tuple(int(v) for v in box.split(","))  # type: ignore[assignment]
    elif kind in ("region", "rows", "table"):
        region = tuple(int(v) for v in rest.split(","))  # type: ignore[assignment]
        label = ""
    elif kind != "text":
        raise ValueError(f"unknown pixel selector kind: {kind}")
    if region is not None and len(region) != 4:
        raise ValueError("a region needs x,y,w,h")
    return _Selector(kind, label, region, ink)


def _center(word: Any) -> tuple[int, int]:
    return int(word.x + word.width / 2), int(word.y + word.height / 2)


def _inside(word: Any, region: tuple[int, int, int, int] | None) -> bool:
    if region is None:
        return True
    cx, cy = _center(word)
    x, y, w, h = region
    return x <= cx < x + w and y <= cy < y + h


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
        self.bound_origin = origin or None
        kind, _, luma = catalog.modal_selector.partition(":")
        if kind != "dim":
            raise ValueError("a pixel catalog needs modal_selector 'dim:<luma>'")
        self.corner_luma = int(luma)
        if not catalog.error_selector.startswith(("text:", "region:")):
            raise ValueError(
                "a pixel catalog needs a 'text:' or 'region:' error_selector"
            )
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
        want = _compact(sel.label)
        found = [w for w in words if _compact(w.text) == want]
        if sel.ink:
            disabled = sel.ink == "disabled"
            found = [
                w
                for w in found
                if (ink_contrast(png, w) < self.disabled_contrast) == disabled
            ]
        return found

    def _anchor_text(self, anchor_id: str) -> str:
        words = self._find(anchor_id)
        return " ".join(" ".join(w.text for w in row) for row in _rows(words))

    def _click_word(self, word: Any) -> None:
        self.screen.click(*_center(word))

    def settle(self) -> None:
        """Wait until two screenshots in a row are the same.

        A screen still changing after ``settle_polls`` waits escalates
        ``UNSETTLED``: nothing is read from or clicked on a moving screen.
        """
        last = hashlib.sha256(self.screen.screenshot()).hexdigest()
        for _ in range(self.settle_polls):
            self.screen.wait(self.settle_s)
            now = hashlib.sha256(self.screen.screenshot()).hexdigest()
            if now == last:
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
                if not piece.interactive and inside_control(png, piece):
                    piece = type(piece)(**{**piece.__dict__, "interactive": True})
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
                        type(word)(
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
        from openadapt_flow.cloud_prepare_bridge import ZeroPhiViolationError
        from openadapt_flow.pixel_prepare_card import extract_pixel_prepare_card

        # A dialog off the authorized origin is never read.
        self.require_origin()
        png = self.screenshot()
        words = self._dialog_words(png)
        if words is None:
            return None
        try:
            card = extract_pixel_prepare_card(
                before_png=None,
                after_png=png,
                portal_origin=self.catalog.portal_origin,
                field_label="Dialog Choice",
                ocr_fn=lambda _png: words,
            )
        except ZeroPhiViolationError:
            # A value on the dialog could not be redacted: stop and ask.
            raise Escalation("UNSEEN_MODAL", "dialog text cannot be redacted") from None
        options = card["unresolved_slots"][0]["allowed_enum_options"]
        return ModalSnapshot(words=list(words), options=list(options))

    def choose_modal_option(self, option: str) -> None:
        self.require_origin()
        # An approved answer is for the dialog as taught, not for one that
        # now shows an error.
        if self.error_banner_visible():
            self.rejections += 1
            raise Escalation("ERROR_BANNER", "an error message is on screen")
        words = self._dialog_words(self.screenshot()) or []
        for word in words:
            if _compact(word.text) == _compact(option):
                self._click_word(word)
                self.settle()
                return
        raise Escalation("OPTION_MISSING", "approved option not on screen")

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
        parsed = _parse_selector(self.catalog.error_selector)
        png = self.screenshot()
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

    def _click_anchor(self, anchor_id: str, index: int = 0) -> None:
        sel = _parse_selector(self.catalog.spec(anchor_id).selector)
        if sel.kind == "region" and sel.region is not None:
            x, y, w, h = sel.region
            self.screen.click(x + w // 2, y + h // 2)
            return
        if sel.kind in ("rows", "table"):
            rows = _rows(self._find(anchor_id))
            if sel.kind == "table":
                rows = rows[1:]
            if not 0 <= index < len(rows):
                raise Escalation("UNKNOWN_ANCHOR", "row is not on screen")
            self._click_word(rows[index][0])
            return
        found = self._find(anchor_id)
        if not found:
            raise Escalation("UNKNOWN_ANCHOR", "control is not on screen")
        self._click_word(found[0])

    # -- kernel API ---------------------------------------------------------
    def fill(self, anchor_id: str, text: str) -> None:
        def run() -> None:
            self._click_anchor(anchor_id)
            self.screen.press("ControlOrMeta+A")
            self.screen.type_text(str(text))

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
    def goto(self, target: str) -> None:
        """Open ``target``; the first call pins the origin if none was given."""
        self.screen.open(target)
        if self.bound_origin is None:
            origin = self.screen.origin()
            if not origin:
                raise Escalation("ORIGIN_NOT_PINNED", "the screen has no origin")
            self.bound_origin = origin
        self.require_origin()
        self.settle()
        self.require_origin()

    def screenshot(self) -> bytes:
        """A screenshot, only while the screen is on the authorized origin."""
        self.require_origin()
        shot = self.screen.screenshot()
        self.require_origin()
        return shot

    def wait(self, seconds: float) -> None:
        self.screen.wait(seconds)


class _PixelPager:
    def __init__(self, kernel: PixelAnchorKernel, **anchors: Any) -> None:
        self.k = kernel
        self.a = anchors

    def identity_text(self) -> str:
        return ocr_word_breaks(self.k._anchor_text(self.a["identity_anchor"]))

    def is_empty(self) -> bool:
        empty = self.a.get("empty_anchor")
        if empty and self.k._find(empty):
            return True
        return not self.k._find(self.a["item_anchor"])

    def page_digest(self) -> str:
        text = _compact(self.k._anchor_text(self.a["item_anchor"]))
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def read_fields(self) -> dict[str, str]:
        return {name: self.k._anchor_text(a) for name, a in self.a["fields"].items()}

    def visible_body(self) -> str:
        return self.k._anchor_text(self.a["body_anchor"])

    def copy_body(self, sentinel: str) -> str:
        self.k.screen.clipboard_write(sentinel)
        self.k._step(lambda: self.k._click_anchor(self.a["copy_anchor"]), settle=True)
        return self.k.screen.clipboard_read()

    def next_state(self) -> bool | None:
        png = self.k.screenshot()
        found = self.k._find(self.a["next_anchor"], png)
        if not found:
            return None
        return ink_contrast(png, found[0]) >= self.k.disabled_contrast

    def advance(self) -> None:
        self.k._step(lambda: self.k._click_anchor(self.a["next_anchor"]), settle=True)

    def wait(self, seconds: float) -> None:
        self.k.wait(seconds)


class _PixelListDetailPager(_PixelPager):
    def detail_identity_text(self) -> str:
        return ocr_word_breaks(self.k._anchor_text(self.a["detail_identity_anchor"]))

    def item_count(self) -> int:
        return len(_rows(self.k._find(self.a["item_anchor"])))

    def open_item(self, index: int) -> None:
        anchor = self.a["item_anchor"]
        self.k._step(lambda: self.k._click_anchor(anchor, int(index)), settle=True)

    def detail_ready(self) -> bool:
        return bool(self.k._find(self.a["detail_ready_anchor"]))

    def detail_digest(self) -> str:
        text = "\n".join(self.k._anchor_text(a) for a in self.a["fields"].values())
        return hashlib.sha256(_compact(text).encode("utf-8")).hexdigest()

    def read_detail(self) -> dict[str, str]:
        return self.read_fields()

    def back(self) -> None:
        back = self.a.get("back_anchor")
        if back:
            self.k._step(lambda: self.k._click_anchor(back), settle=True)
        else:
            self.k._step(lambda: self.k.screen.press("Alt+ArrowLeft"), settle=True)

    def next_state(self) -> bool | None:
        if self.k._find(self.a["next_anchor"]):
            return True
        if self.k._find(self.a["next_disabled_anchor"]):
            return False
        return None
