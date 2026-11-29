"""Set-of-Mark (SoM) local candidate tagging for VLM grounding.

Proposes candidate UI controls (buttons, inputs, dropdowns, icons, and rows)
from a screenshot plus optional OCR boxes, overlays high-contrast numbered
tags ``[1]..[N]``, and parses a VLM's discrete tag choice back to exact pixel
coordinates with zero coordinate-space drift across providers.

Pillow, NumPy, and OpenCV are imported lazily inside functions so importing
this module never loads the optional ``vision`` stack.
"""

from __future__ import annotations

import io
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from openadapt_flow.ir import Point, Region
from openadapt_flow.runtime.grounder import GrounderMatch
from openadapt_flow.runtime.synthetic_twin_mask import OcrTextBox

DEFAULT_MAX_SOM_CANDIDATES = 48

_OUTLINE_PALETTE: tuple[tuple[int, int, int], ...] = (
    (220, 38, 38),
    (217, 119, 6),
    (2, 132, 199),
    (147, 51, 234),
    (22, 163, 74),
)


@dataclass(frozen=True)
class SomCandidate:
    """One Set-of-Mark candidate UI region in screenshot pixel coordinates."""

    tag_id: int
    x: int
    y: int
    w: int
    h: int
    source: str = "widget"
    text: str = ""

    @property
    def region(self) -> Region:
        """Bounding box ``(x, y, w, h)`` in screenshot pixels."""
        return (self.x, self.y, self.w, self.h)

    @property
    def center(self) -> Point:
        """Integer center point ``(cx, cy)`` inside the candidate box."""
        return (self.x + self.w // 2, self.y + self.h // 2)


def _iou(first: Region, second: Region) -> float:
    ax0, ay0, aw, ah = first
    bx0, by0, bw, bh = second
    ix0 = max(ax0, bx0)
    iy0 = max(ay0, by0)
    ix1 = min(ax0 + aw, bx0 + bw)
    iy1 = min(ay0 + ah, by0 + bh)
    inter = max(0, ix1 - ix0) * max(0, iy1 - iy0)
    if inter == 0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return float(inter) / max(1.0, float(union))


def _box_center(box: Region) -> tuple[float, float]:
    return (box[0] + box[2] / 2.0, box[1] + box[3] / 2.0)


def _contains_center(outer: Region, inner: Region) -> bool:
    ox, oy, ow, oh = outer
    cx, cy = _box_center(inner)
    return (ox - 2.0) <= cx <= (ox + ow + 2.0) and (oy - 2.0) <= cy <= (oy + oh + 2.0)


def _detect_widgets_cv2(png_bytes: bytes) -> Optional[list[Region]]:
    """Detect rectangular UI widgets using OpenCV Canny contours, if installed."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None

    arr = cv2.imdecode(np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if arr is None:
        return []
    h, w = arr.shape[:2]
    gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)

    edges = cv2.Canny(gray, 25, 90)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel)
    contours, _ = cv2.findContours(closed, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)

    raw_widgets: list[Region] = []
    max_w = w * 0.90
    max_h = min(120.0, h * 0.35)
    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        if bw < 22 or bh < 18:
            continue
        if bw > max_w or bh > max_h:
            continue
        area = cv2.contourArea(cnt)
        if area / max(1.0, float(bw * bh)) < 0.65:
            continue
        raw_widgets.append((int(x), int(y), int(bw), int(bh)))
    return raw_widgets


def _detect_widgets_pillow_numpy(png_bytes: bytes) -> list[Region]:
    """Detect rectangular UI widgets using pure Pillow + NumPy edge components."""
    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        return []

    try:
        with Image.open(io.BytesIO(png_bytes)) as raw_img:
            gray = raw_img.convert("L")
            arr = np.asarray(gray, dtype=np.int16)
    except Exception:  # noqa: BLE001 - safe abstention on undecodable bytes
        return []

    h, w = arr.shape
    if h < 18 or w < 22:
        return []

    gx = np.abs(arr[:, 1:] - arr[:, :-1])
    gy = np.abs(arr[1:, :] - arr[:-1, :])
    edge = np.zeros((h, w), dtype=bool)
    edge[:, 1:] |= gx >= 22
    edge[1:, :] |= gy >= 22

    # 3x3 cross dilation closes 1px border gaps along rounded corners.
    dilated = edge.copy()
    dilated[1:, :] |= edge[:-1, :]
    dilated[:-1, :] |= edge[1:, :]
    dilated[:, 1:] |= edge[:, :-1]
    dilated[:, :-1] |= edge[:, 1:]

    # Connected components over horizontal edge runs with union-find.
    parent: list[int] = []
    bounds: list[list[int]] = []  # [min_x, min_y, max_x, max_y]

    def _find(idx: int) -> int:
        while parent[idx] != idx:
            parent[idx] = parent[parent[idx]]
            idx = parent[idx]
        return idx

    def _union(a: int, b: int) -> int:
        ra, rb = _find(a), _find(b)
        if ra == rb:
            return ra
        if ra > rb:
            ra, rb = rb, ra
        parent[rb] = ra
        ba, bb = bounds[ra], bounds[rb]
        if bb[0] < ba[0]:
            ba[0] = bb[0]
        if bb[1] < ba[1]:
            ba[1] = bb[1]
        if bb[2] > ba[2]:
            ba[2] = bb[2]
        if bb[3] > ba[3]:
            ba[3] = bb[3]
        return ra

    prev_runs: list[tuple[int, int, int]] = []  # (start_x, end_x_excl, comp_id)
    for y in range(h):
        row = dilated[y]
        if not row.any():
            prev_runs = []
            continue
        padded = np.empty(w + 2, dtype=np.int8)
        padded[0] = 0
        padded[1:-1] = row
        padded[-1] = 0
        diff = np.diff(padded)
        starts = np.flatnonzero(diff == 1)
        ends = np.flatnonzero(diff == -1)

        cur_runs: list[tuple[int, int, int]] = []
        p_idx = 0
        n_prev = len(prev_runs)
        for sx_np, ex_np in zip(starts, ends):
            sx, ex = int(sx_np), int(ex_np)
            comp = -1
            while p_idx < n_prev and prev_runs[p_idx][1] < sx:
                p_idx += 1
            scan = p_idx
            while scan < n_prev and prev_runs[scan][0] <= ex:
                p_comp = _find(prev_runs[scan][2])
                if comp == -1:
                    comp = p_comp
                else:
                    comp = _union(comp, p_comp)
                scan += 1
            if comp == -1:
                comp = len(parent)
                parent.append(comp)
                bounds.append([sx, y, ex - 1, y])
            else:
                b = bounds[comp]
                if sx < b[0]:
                    b[0] = sx
                if (ex - 1) > b[2]:
                    b[2] = ex - 1
                if y > b[3]:
                    b[3] = y
            cur_runs.append((sx, ex, comp))
        prev_runs = cur_runs

    raw_widgets: list[Region] = []
    max_w = w * 0.90
    max_h = min(120.0, h * 0.35)
    seen_roots: set[int] = set()
    for idx in range(len(parent)):
        root = _find(idx)
        if root in seen_roots:
            continue
        seen_roots.add(root)
        x0, y0, x1, y1 = bounds[root]
        bw = x1 - x0 + 1
        bh = y1 - y0 + 1
        if bw < 22 or bh < 18 or bw > max_w or bh > max_h:
            continue
        # Verify rectangular perimeter support (top, bottom, left, right bands).
        top_cov = float(dilated[y0 : min(h, y0 + 3), x0 : x1 + 1].any(axis=0).mean())
        bot_cov = float(
            dilated[max(0, y1 - 2) : y1 + 1, x0 : x1 + 1].any(axis=0).mean()
        )
        left_cov = float(dilated[y0 : y1 + 1, x0 : min(w, x0 + 3)].any(axis=1).mean())
        right_cov = float(
            dilated[y0 : y1 + 1, max(0, x1 - 2) : x1 + 1].any(axis=1).mean()
        )
        if min(top_cov, bot_cov, left_cov, right_cov) < 0.55:
            continue
        raw_widgets.append((x0, y0, bw, bh))
    return raw_widgets


def _filter_widgets(raw_widgets: list[Region]) -> list[Region]:
    """Deduplicate nested/overlapping visual widget boxes and strip icon strokes."""
    sorted_widgets = sorted(raw_widgets, key=lambda b: b[2] * b[3])
    kept: list[Region] = []
    for wb in sorted_widgets:
        if any(_iou(wb, kw) > 0.55 for kw in kept):
            continue
        enclosed = sum(1 for kw in kept if _contains_center(wb, kw))
        if enclosed >= 2 and wb[3] > 56:
            continue
        kept.append(wb)

    cleaned: list[Region] = []
    for i, wb in enumerate(kept):
        is_inner_icon = False
        for j, other in enumerate(kept):
            if i == j:
                continue
            if (
                other[2] <= 68
                and other[3] <= 68
                and other[2] * other[3] > wb[2] * wb[3]
                and _contains_center(other, wb)
                and other[0] <= wb[0]
                and other[1] <= wb[1]
                and other[0] + other[2] >= wb[0] + wb[2]
                and other[1] + other[3] >= wb[1] + wb[3]
            ):
                is_inner_icon = True
                break
        if not is_inner_icon:
            cleaned.append(wb)
    return cleaned


def propose_som_candidates(
    png_bytes: bytes,
    *,
    ocr_boxes: Optional[Sequence[OcrTextBox]] = None,
    max_candidates: int = DEFAULT_MAX_SOM_CANDIDATES,
) -> list[SomCandidate]:
    """Propose candidate UI elements locally from screenshot pixels and optional OCR.

    Uses OpenCV contour detection when ``cv2`` is installed and falls back to
    a pure Pillow + NumPy edge-component detector otherwise. Optional OCR boxes
    are merged for text-only controls and unbordered rows.

    Returns an empty list on invalid image bytes or when ``max_candidates <= 0``.
    """
    if max_candidates <= 0 or not png_bytes:
        return []

    raw_widgets = _detect_widgets_cv2(png_bytes)
    if raw_widgets is None:
        raw_widgets = _detect_widgets_pillow_numpy(png_bytes)
    cleaned_widgets = _filter_widgets(raw_widgets)

    ocr_items: list[tuple[Region, str]] = []
    if ocr_boxes:
        for box in ocr_boxes:
            x, y, bw, bh = box.region
            if bw >= 8 and bh >= 8:
                ocr_items.append(((int(x), int(y), int(bw), int(bh)), box.text.strip()))

    widget_texts: list[str] = []
    ocr_count_in_widget: list[int] = []
    for wb in cleaned_widgets:
        inside = [txt for ob, txt in ocr_items if _contains_center(wb, ob) and txt]
        ocr_count_in_widget.append(
            sum(1 for ob, _ in ocr_items if _contains_center(wb, ob))
        )
        widget_texts.append(" ".join(inside))

    widget_entries: list[tuple[Region, str, str]] = [
        (wb, "widget", txt) for wb, txt in zip(cleaned_widgets, widget_texts)
    ]
    ocr_entries: list[tuple[Region, str, str]] = []

    for ob, txt in ocr_items:
        ocx, ocy = _box_center(ob)
        covered = False
        for idx, wb in enumerate(cleaned_widgets):
            if not _contains_center(wb, ob):
                continue
            if ocr_count_in_widget[idx] == 1 and wb[3] <= 68:
                covered = True
                break
            if wb[2] <= max(ob[2] * 3.5, 220.0) and wb[3] <= max(ob[3] * 3.0, 68.0):
                wcx, wcy = _box_center(wb)
                if abs(wcx - ocx) <= max(wb[2] * 0.4, 30.0) and abs(wcy - ocy) <= 20.0:
                    covered = True
                    break
        if not covered:
            ocr_entries.append((ob, "ocr", txt))

    deduped_widgets: list[tuple[Region, str, str]] = []
    for region, src, txt in widget_entries:
        if any(_iou(region, fb) > 0.60 for fb, _, _ in deduped_widgets):
            continue
        deduped_widgets.append((region, src, txt))

    deduped_ocr: list[tuple[Region, str, str]] = []
    for region, src, txt in ocr_entries:
        if any(_iou(region, fb) > 0.60 for fb, _, _ in deduped_widgets) or any(
            _iou(region, fb) > 0.60 for fb, _, _ in deduped_ocr
        ):
            continue
        deduped_ocr.append((region, src, txt))

    # Prioritize visual controls when capping to max_candidates, then sort the
    # retained candidates in reading order so tag IDs [1]..[N] scan naturally.
    deduped_widgets.sort(key=lambda item: (item[0][1] // 14, item[0][0]))
    deduped_ocr.sort(key=lambda item: (item[0][1] // 14, item[0][0]))
    selected = deduped_widgets[:max_candidates]
    remaining = max_candidates - len(selected)
    if remaining > 0:
        selected.extend(deduped_ocr[:remaining])
    selected.sort(key=lambda item: (item[0][1] // 14, item[0][0]))

    return [
        SomCandidate(
            tag_id=idx + 1,
            x=region[0],
            y=region[1],
            w=region[2],
            h=region[3],
            source=src,
            text=txt,
        )
        for idx, (region, src, txt) in enumerate(selected)
    ]


def _load_badge_font(size: int = 12) -> Any:
    from PIL import ImageFont

    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def render_som_overlay(
    png_bytes: bytes,
    candidates: Sequence[SomCandidate],
) -> bytes:
    """Draw high-contrast numbered Set-of-Mark boxes ``[1]..[N]`` on a PNG."""
    from PIL import Image, ImageDraw

    with Image.open(io.BytesIO(png_bytes)) as raw_img:
        img = raw_img.convert("RGB")
    w, h = img.size
    draw = ImageDraw.Draw(img)
    font = _load_badge_font(12)

    for cand in candidates:
        color = _OUTLINE_PALETTE[(cand.tag_id - 1) % len(_OUTLINE_PALETTE)]
        x0 = max(0, min(w - 1, cand.x))
        y0 = max(0, min(h - 1, cand.y))
        x1 = max(x0, min(w - 1, cand.x + cand.w))
        y1 = max(y0, min(h - 1, cand.y + cand.h))
        draw.rectangle((x0, y0, x1, y1), outline=color, width=2)

        label = str(cand.tag_id)
        tb = draw.textbbox((0, 0), label, font=font)
        tw = int(tb[2] - tb[0]) + 6
        th = int(tb[3] - tb[1]) + 4

        bx0 = max(0, min(w - tw - 1, x0))
        by0 = y0 - th if y0 >= th else y0
        bx1 = min(w - 1, bx0 + tw)
        by1 = min(h - 1, by0 + th)
        draw.rectangle(
            (bx0, by0, bx1, by1),
            fill=(255, 240, 60),
            outline=(15, 15, 15),
            width=1,
        )
        draw.text((bx0 + 3, by0 + 1), label, fill=(10, 10, 10), font=font)

    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def build_som_prompt(
    intent: str,
    ocr_text: Optional[str],
    num_tags: int,
) -> str:
    """Build the Set-of-Mark discrete tag selection prompt for a vision model."""
    return (
        "This screenshot has candidate UI elements outlined with numbered yellow tags "
        f"[1] through [{num_tags}]. Each yellow number badge sits at the top-left "
        "corner of its outlined box.\n"
        f"Target intent: {intent}\n"
        f"Target text label (may be stale): {ocr_text or '(none)'}\n\n"
        "Pick the SINGLE numbered box that matches the target control to click.\n"
        'Reply with ONLY a JSON object: {"tag": <int>, "confidence": <float>} '
        "where confidence is between 0.0 and 1.0.\n"
        "If no numbered box matches the target clearly or it is ambiguous, reply "
        'with ONLY {"abstain": true, "confidence": 0.0}.'
    )


def _extract_json_object(text: str) -> Optional[dict[str, Any]]:
    if not text:
        return None
    cleaned = re.sub(r"```(?:json)?", "", text).strip()
    for match in re.finditer(r"\{[^{}]*\}", cleaned, re.DOTALL):
        try:
            obj = json.loads(match.group(0))
            if isinstance(obj, dict):
                return obj
        except ValueError:
            continue
    fallback = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if fallback is not None:
        try:
            obj = json.loads(fallback.group(0))
            if isinstance(obj, dict):
                return obj
        except ValueError:
            return None
    return None


def parse_som_selection(
    raw_text: str,
    candidates: Sequence[SomCandidate],
    *,
    min_confidence: float = 0.5,
) -> Optional[GrounderMatch]:
    """Parse a VLM's JSON tag reply into a :class:`GrounderMatch`, or ``None``.

    Accepts ``{"tag": <int>, "confidence": <float>}`` and rejects ``{"abstain": true}``,
    malformed JSON, non-integer or out-of-range tags, and confidence below
    ``min_confidence`` or above ``1.0``.
    """
    if not candidates:
        return None
    obj = _extract_json_object(raw_text)
    if obj is None:
        return None
    if obj.get("abstain") is True:
        return None

    raw_tag = obj.get("tag")
    if isinstance(raw_tag, bool) or not isinstance(raw_tag, (int, float)):
        return None
    if isinstance(raw_tag, float) and (
        not math.isfinite(raw_tag) or not raw_tag.is_integer()
    ):
        return None
    tag_id = int(raw_tag)

    raw_conf = obj.get("confidence", 0.5)
    if (
        isinstance(raw_conf, bool)
        or not isinstance(raw_conf, (int, float))
        or not math.isfinite(raw_conf)
    ):
        return None
    confidence = float(raw_conf)
    if confidence < min_confidence or confidence > 1.0:
        return None

    for cand in candidates:
        if cand.tag_id == tag_id:
            return GrounderMatch(
                point=cand.center,
                region=cand.region,
                confidence=confidence,
            )
    return None
