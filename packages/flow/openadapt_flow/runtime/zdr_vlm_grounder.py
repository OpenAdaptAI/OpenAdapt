"""Fail-safe ZDR/BAA VLM grounder with optional Synthetic-Twin masking and anchor cache.

Calls an OpenAI-compatible vision chat-completions endpoint under Zero Data
Retention (ZDR) / BAA controls. On any failure (timeout, HTTP error, missing
ZDR confirmation header, malformed JSON, low confidence, or missing/out-of-bounds
coordinates), :meth:`ZdrVlmGrounder.locate` returns ``None`` so the resolution
ladder halts safely instead of clicking an unverified point.

When a :class:`HealedAnchorCache` is attached, unverified VLM predictions are
not cached automatically by default. Callers commit a grounded target via
:meth:`ZdrVlmGrounder.record_verified_anchor` after post-action verification
succeeds so subsequent runs reuse the healed anchor with zero HTTP calls. Each
cached anchor carries three grayscale fingerprints of the verification screen:
a crop around the verified point (the control), the full-width row band
through it (the record the control belongs to, e.g. the patient's name and ID
cells in a list row), and a taller full-width card band around it (a record
laid out over several lines, e.g. a name above its ``Open`` button). A later
lookup is a hit only when all three still match at the cached point and no
other row on the current screen shows the same control with the same row
band, so an anchor is never replayed onto a different screen, onto another
record's row or card after the rows reorder, or onto a row whose record is
gone.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import io
import json
import math
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import httpx

from openadapt_flow.ir import Point, Region
from openadapt_flow.runtime.grounder import GrounderMatch
from openadapt_flow.runtime.som_grounder import (
    DEFAULT_MAX_SOM_CANDIDATES,
    SomCandidate,
    build_som_prompt,
    parse_som_selection,
    propose_som_candidates,
    render_som_overlay,
)
from openadapt_flow.runtime.synthetic_twin_mask import (
    MaskReport,
    OcrTextBox,
    SyntheticTwinProjector,
    mask_screenshot_png,
    unmask_text,
)

_REGION_HALF_W = 20
_REGION_HALF_H = 10
_DEFAULT_MAX_IMAGE_DIM = 1600
_ZDR_ACCEPTED_VALUES = frozenset({"true", "1", "enforced", "zero", "none", "yes"})
# Target fingerprint: grayscale crop of +/- these many pixels around the point.
_FINGERPRINT_HALF_W = 40
_FINGERPRINT_HALF_H = 16
# Gray-level step (0-255) that counts a pixel as ink, or as changed.
_FINGERPRINT_INK_DELTA = 40
# Largest share of ink pixels (foreground in either crop) that may differ for
# the crop to still re-match. Measured over ink, not the whole crop, so a
# different label inside the same button outline does not average away.
_FINGERPRINT_MAX_INK_MISMATCH = 0.15
# Smallest gray-level standard deviation for a crop to identify anything.
_FINGERPRINT_MIN_STDDEV = 4.0
# The row band spans the full screen width at the crop's height. Outside the
# control's own crop it must match exactly (no pixel off by more than
# ``_FINGERPRINT_INK_DELTA``): it identifies the record, and two records can
# differ by one glyph (``MRN-1006`` and ``MRN-1008``). A changed band falls
# through to the VLM.
# The card band spans the full screen width at +/- this many pixels around the
# point, so a record drawn over two or three lines (a name ~28 px above its
# button) is part of the fingerprint. It too must match exactly outside the
# control's crop.
_CARD_HALF_H = 48
_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)

_ZDR_PROMPT = (
    "Locate the UI control described below on the screenshot.\n"
    "Target intent: {intent}\n"
    "Target text label (may be stale): {ocr_text}\n"
    "Image dimensions: {width}x{height} pixels.\n\n"
    "Reply with ONLY a JSON object containing pixel coordinates and confidence "
    'between 0.0 and 1.0, for example {{"x": 123, "y": 45, "confidence": 0.92}}. '
    "If the target is not clearly visible or is ambiguous, reply with ONLY "
    '{{"x": null, "y": null, "confidence": 0.0}}.'
)


def _png_dims(png_bytes: bytes) -> tuple[int, int]:
    """Return ``(width, height)`` of a PNG byte payload."""
    from PIL import Image

    with Image.open(io.BytesIO(png_bytes)) as raw_img:
        return raw_img.size


def _downscale_png(
    png_bytes: bytes, max_dim: int
) -> tuple[bytes, float, tuple[int, int], tuple[int, int]]:
    """Downscale a PNG so its longest side is at most ``max_dim``.

    Returns:
        ``(sent_png, scale, (orig_w, orig_h), (sent_w, sent_h))``.
    """
    from PIL import Image

    with Image.open(io.BytesIO(png_bytes)) as raw_img:
        img = raw_img.convert("RGB")
        orig_w, orig_h = img.size
        longest = max(orig_w, orig_h)
        if longest <= max_dim:
            return png_bytes, 1.0, (orig_w, orig_h), (orig_w, orig_h)
        scale = max_dim / float(longest)
        new_w = max(1, int(round(orig_w * scale)))
        new_h = max(1, int(round(orig_h * scale)))
        resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        resized.save(buf, format="PNG")
        return buf.getvalue(), scale, (orig_w, orig_h), (new_w, new_h)


def _extract_json_object(text: str) -> Optional[dict[str, Any]]:
    """Parse the reply's single JSON object, or ``None`` when it is not exactly one.

    The whole reply (optionally inside a code fence) is parsed first. Failing
    that, every top-level JSON value in the text is decoded, and the reply is
    accepted only when exactly one of them is present and it is an object. A
    reply that echoes the prompt's example object before its answer therefore
    abstains instead of being read as the example.
    """
    stripped = text.strip()
    fenced = _JSON_FENCE_RE.match(stripped)
    if fenced is not None:
        stripped = fenced.group(1).strip()
    try:
        parsed = json.loads(stripped)
    except ValueError:
        pass
    else:
        return parsed if isinstance(parsed, dict) else None

    decoder = json.JSONDecoder()
    found: list[Any] = []
    pos = 0
    while True:
        starts = [
            i for i in (stripped.find("{", pos), stripped.find("[", pos)) if i != -1
        ]
        if not starts:
            break
        start = min(starts)
        try:
            value, end = decoder.raw_decode(stripped, start)
        except ValueError:
            pos = start + 1
            continue
        found.append(value)
        pos = end
    if len(found) != 1 or not isinstance(found[0], dict):
        return None
    return found[0]


def _gray_screen(screen_png: bytes) -> Any:
    """Decode ``screen_png`` into a grayscale Pillow image."""
    from PIL import Image

    with Image.open(io.BytesIO(screen_png)) as raw_img:
        return raw_img.convert("L")


def _crop_box(dims: tuple[int, int], point: Point) -> tuple[int, int, int, int]:
    """The fingerprint crop box around ``point``, clipped to ``dims``."""
    w, h = dims
    px, py = int(point[0]), int(point[1])
    return (
        max(0, px - _FINGERPRINT_HALF_W),
        max(0, py - _FINGERPRINT_HALF_H),
        min(w, px + _FINGERPRINT_HALF_W),
        min(h, py + _FINGERPRINT_HALF_H),
    )


def _band_box(
    dims: tuple[int, int], crop: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    """The full-width row band at the height of ``crop``."""
    return (0, crop[1], dims[0], crop[3])


def _card_box(dims: tuple[int, int], point: Point) -> tuple[int, int, int, int]:
    """The full-width card band around ``point``, clipped to ``dims``."""
    w, h = dims
    py = int(point[1])
    return (0, max(0, py - _CARD_HALF_H), w, min(h, py + _CARD_HALF_H))


def _gray_stddev(gray: bytes) -> float:
    if not gray:
        return 0.0
    mean = sum(gray) / len(gray)
    return math.sqrt(sum((v - mean) ** 2 for v in gray) / len(gray))


def _threshold_lut(predicate: Callable[[int], bool]) -> list[int]:
    return [255 if predicate(v) else 0 for v in range(256)]


# Marks a pixel of a difference image as changed.
_CHANGED_LUT = _threshold_lut(lambda v: v > _FINGERPRINT_INK_DELTA)


def _ink_lut(want: Any) -> list[int]:
    """Marks a pixel as ink: off ``want``'s most common gray level."""
    hist = want.histogram()
    background = max(range(256), key=hist.__getitem__)
    return _ink_luts()[background]


@functools.lru_cache(maxsize=1)
def _ink_luts() -> tuple[list[int], ...]:
    return tuple(
        [255 if abs(v - bg) > _FINGERPRINT_INK_DELTA else 0 for v in range(256)]
        for bg in range(256)
    )


def _ink_mismatch(want: Any, got: Any) -> float:
    """Share of ink pixels that differ between two same-size gray images.

    Ink is any pixel more than ``_FINGERPRINT_INK_DELTA`` from ``want``'s most
    common gray level in either image. Returns ``inf`` when the sizes differ
    or neither image has ink.
    """
    from PIL import ImageChops

    if want.size != got.size or not want.size[0] or not want.size[1]:
        return math.inf
    ink_lut = _ink_lut(want)
    ink = ImageChops.lighter(want.point(ink_lut), got.point(ink_lut))
    changed = ImageChops.darker(
        ImageChops.difference(want, got).point(_CHANGED_LUT), ink
    )
    ink_count = ink.histogram()[255]
    return changed.histogram()[255] / ink_count if ink_count else math.inf


def _band_matches(want: Any, got: Any, crop_x: tuple[int, int]) -> bool:
    """Whether a row band matches exactly outside the control's crop columns."""
    from PIL import ImageChops

    if want.size != got.size:
        return False
    w, h = want.size
    changed = ImageChops.difference(want, got).point(_CHANGED_LUT)
    for x0, x1 in ((0, crop_x[0]), (crop_x[1], w)):
        if x1 > x0 and changed.crop((x0, 0, x1, h)).getbbox() is not None:
            return False
    return True


def _card_matches(
    want: Any,
    got: Any,
    card_box: tuple[int, int, int, int],
    crop_box: tuple[int, int, int, int],
) -> bool:
    """Whether a card band matches exactly everywhere but the control's crop."""
    from PIL import ImageChops

    if want.size != got.size:
        return False
    changed = ImageChops.difference(want, got).point(_CHANGED_LUT)
    changed.paste(
        0,
        (
            crop_box[0] - card_box[0],
            crop_box[1] - card_box[1],
            crop_box[2] - card_box[0],
            crop_box[3] - card_box[1],
        ),
    )
    return changed.getbbox() is None


def _target_matches(
    screen: Any,
    crop_box: tuple[int, int, int, int],
    want_crop: Any,
    want_band: Any,
) -> bool:
    """Whether ``screen`` shows the recorded control and row band at ``crop_box``."""
    return _ink_mismatch(
        want_crop, screen.crop(crop_box)
    ) <= _FINGERPRINT_MAX_INK_MISMATCH and _band_matches(
        want_band,
        screen.crop(_band_box(screen.size, crop_box)),
        (crop_box[0], crop_box[2]),
    )


def _other_row_matches(
    screen: Any,
    crop_box: tuple[int, int, int, int],
    want_crop: Any,
    want_band: Any,
) -> bool:
    """Whether another row of ``screen`` shows the same control and row band.

    Scans every vertical offset of the crop at the cached ``x`` that does not
    overlap the cached row. Two rows with the same control and identical row
    content cannot be told apart, so the cached point is ambiguous.
    """
    x0, y0, x1, y1 = crop_box
    height = y1 - y0
    for top in range(0, screen.size[1] - height + 1):
        if abs(top - y0) < height:
            continue
        if _target_matches(screen, (x0, top, x1, top + height), want_crop, want_band):
            return True
    return False


def _openai_message_text(data: dict[str, Any]) -> str:
    """Extract assistant text content from an OpenAI chat-completions payload."""
    try:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            return ""
        message = choices[0].get("message")
        if not isinstance(message, dict):
            return ""
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
    except (AttributeError, IndexError, KeyError, TypeError):
        return ""
    return ""


def _default_ocr_provider(screen_png: bytes) -> Sequence[OcrTextBox]:
    """Lazy OCR helper using ``openadapt_flow.vision.ocr`` when installed."""
    from openadapt_flow.vision.ocr import ocr

    lines = ocr(screen_png)
    return [OcrTextBox.from_ocr_line(line) for line in lines]


def _scale_ocr_boxes(
    boxes: Sequence[OcrTextBox],
    scale: float,
) -> list[OcrTextBox]:
    """Scale OCR bounding boxes into downscaled image pixel coordinates."""
    if scale == 1.0:
        return list(boxes)
    scaled: list[OcrTextBox] = []
    for box in boxes:
        x, y, w, h = box.region
        scaled.append(
            OcrTextBox(
                text=box.text,
                region=(
                    max(0, int(round(x * scale))),
                    max(0, int(round(y * scale))),
                    max(1, int(round(w * scale))),
                    max(1, int(round(h * scale))),
                ),
                confidence=box.confidence,
            )
        )
    return scaled


def _rescale_match(
    match: GrounderMatch,
    *,
    scale: float,
    orig_dims: tuple[int, int],
) -> GrounderMatch:
    """Map a match from downscaled image coordinates back to original pixels."""
    if scale == 1.0:
        return match
    orig_w, orig_h = orig_dims
    rx, ry, rw, rh = match.region
    x0 = max(0, min(orig_w - 1, int(round(rx / scale))))
    y0 = max(0, min(orig_h - 1, int(round(ry / scale))))
    w = max(1, min(orig_w - x0, int(round(rw / scale))))
    h = max(1, min(orig_h - y0, int(round(rh / scale))))
    px = max(0, min(orig_w - 1, x0 + w // 2))
    py = max(0, min(orig_h - 1, y0 + h // 2))
    return GrounderMatch(
        point=(px, py),
        region=(x0, y0, w, h),
        confidence=match.confidence,
    )


class HealedAnchorCache:
    """In-memory and optional JSON-file cache for VLM-grounded local anchors.

    Once a shifted target is grounded by the VLM and verified, subsequent runs
    with the same ``(intent, ocr_text, width, height)`` reuse the cached
    :class:`GrounderMatch` locally at zero API cost, but only when, on the
    current screen, the grayscale crop around the cached point, the full-width
    row band through it and the taller card band around it all still match
    what was recorded at verification time, and no other row shows the same
    crop and row band. A reordered list, a changed card, or a missing record
    therefore misses and falls through to the VLM. Entries without all three
    fingerprints (older cache files) never hit.

    The cache file stores those grayscale pixels, and a row band usually holds
    the record's identifying cells, so treat the file as PHI: keep it on the
    local machine with the same protection as the screenshots themselves.
    """

    def __init__(self, cache_path: Optional[Path | str] = None) -> None:
        self._path: Optional[Path] = (
            Path(cache_path) if cache_path is not None else None
        )
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}
        self.hits: int = 0
        self.misses: int = 0
        self.fingerprint_rejects: int = 0
        if self._path is not None and self._path.is_file():
            self._load_file()

    @staticmethod
    def make_key(
        intent: str,
        ocr_text: Optional[str],
        dims: tuple[int, int],
    ) -> str:
        raw = json.dumps(
            {
                "intent": intent.strip(),
                "ocr_text": (ocr_text or "").strip(),
                "w": int(dims[0]),
                "h": int(dims[1]),
            },
            sort_keys=True,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get(
        self,
        intent: str,
        ocr_text: Optional[str],
        screen_png: bytes,
    ) -> Optional[GrounderMatch]:
        """Return the cached match if its target fingerprint re-matches ``screen_png``."""
        dims = _png_dims(screen_png)
        key = self.make_key(intent, ocr_text, dims)
        with self._lock:
            entry = self._entries.get(key)
        if entry is None:
            with self._lock:
                self.misses += 1
            return None
        try:
            from PIL import Image

            point = (int(entry["point"][0]), int(entry["point"][1]))
            fingerprint = entry["fingerprint"]
            want_box = tuple(int(v) for v in fingerprint["box"])
            want_band_box = tuple(int(v) for v in fingerprint["band"]["box"])
            want_card_box = tuple(int(v) for v in fingerprint["card"]["box"])
            screen = _gray_screen(screen_png)
            box = _crop_box(screen.size, point)
            want_crop = Image.frombytes(
                "L",
                (want_box[2] - want_box[0], want_box[3] - want_box[1]),
                base64.standard_b64decode(fingerprint["gray"]),
            )
            want_band = Image.frombytes(
                "L",
                (
                    want_band_box[2] - want_band_box[0],
                    want_band_box[3] - want_band_box[1],
                ),
                base64.standard_b64decode(fingerprint["band"]["gray"]),
            )
            want_card = Image.frombytes(
                "L",
                (
                    want_card_box[2] - want_card_box[0],
                    want_card_box[3] - want_card_box[1],
                ),
                base64.standard_b64decode(fingerprint["card"]["gray"]),
            )
            card_box = _card_box(screen.size, point)
            matched = (
                box == want_box
                and want_band_box == _band_box(screen.size, box)
                and want_card_box == card_box
                and _target_matches(screen, box, want_crop, want_band)
                and _card_matches(want_card, screen.crop(card_box), card_box, box)
                and not _other_row_matches(screen, box, want_crop, want_band)
            )
            match = GrounderMatch(
                point=point,
                region=(
                    int(entry["region"][0]),
                    int(entry["region"][1]),
                    int(entry["region"][2]),
                    int(entry["region"][3]),
                ),
                confidence=float(entry["confidence"]),
            )
        except (KeyError, IndexError, TypeError, ValueError):
            matched = False
        with self._lock:
            if not matched:
                self.misses += 1
                self.fingerprint_rejects += 1
                return None
            self.hits += 1
        return match

    def put(
        self,
        intent: str,
        ocr_text: Optional[str],
        screen_png: bytes,
        match: GrounderMatch,
    ) -> bool:
        """Store ``match`` with fingerprints of ``screen_png`` at its point.

        The fingerprints are the crop around the point, the full-width row
        band through it and the full-width card band around it. Returns
        ``False`` without storing when the crop is featureless (a blank area
        would re-match any other blank area).
        """
        screen = _gray_screen(screen_png)
        box = _crop_box(screen.size, match.point)
        gray = screen.crop(box).tobytes()
        if _gray_stddev(gray) < _FINGERPRINT_MIN_STDDEV:
            return False
        band_box = _band_box(screen.size, box)
        band = screen.crop(band_box).tobytes()
        card_box = _card_box(screen.size, match.point)
        card = screen.crop(card_box).tobytes()
        key = self.make_key(intent, ocr_text, screen.size)
        record = {
            "point": list(match.point),
            "region": list(match.region),
            "confidence": float(match.confidence),
            "fingerprint": {
                "box": list(box),
                "gray": base64.standard_b64encode(gray).decode("ascii"),
                "band": {
                    "box": list(band_box),
                    "gray": base64.standard_b64encode(band).decode("ascii"),
                },
                "card": {
                    "box": list(card_box),
                    "gray": base64.standard_b64encode(card).decode("ascii"),
                },
            },
        }
        with self._lock:
            self._entries[key] = record
            if self._path is not None:
                self._save_file()
        return True

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def hit_rate(self) -> float:
        total = self.hits + self.misses
        return (self.hits / total) if total > 0 else 0.0

    def _load_file(self) -> None:
        assert self._path is not None
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._entries = {
                    str(k): v for k, v in data.items() if isinstance(v, dict)
                }
        except (OSError, ValueError):
            self._entries = {}

    def _save_file(self) -> None:
        assert self._path is not None
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(self._entries, indent=2, sort_keys=True),
            encoding="utf-8",
        )


@dataclass
class ZdrGrounderStats:
    """Telemetry counters for :class:`ZdrVlmGrounder`."""

    http_calls: int = 0
    cache_hits: int = 0
    resolved: int = 0
    abstentions: int = 0


class ZdrVlmGrounder:
    """OpenAI-compatible ZDR/BAA VLM grounder conforming to ``Grounder``.

    Properties:
    - Enforces Zero Data Retention headers when ``require_zdr_header=True``.
    - Automatically downscales screenshots to ``<= max_image_dim`` (default 1600px)
      and maps returned coordinates back to original pixel space.
    - Supports optional :class:`SyntheticTwinProjector` visual + prompt masking.
    - Defaults to Set-of-Mark (SoM) discrete candidate tagging (``use_som=True``):
      masks PHI first (if a projector is attached), overlays numbered tags
      ``[1]..[N]``, asks the VLM for a single tag ID, and maps the tag back to
      the exact pixel center with zero coordinate-space drift across providers.
    - Supports optional :class:`HealedAnchorCache` for local zero-cost reuse.
    - Returns ``None`` (abstain) on any transport error, timeout, missing ZDR
      confirmation header, malformed JSON, low confidence, or invalid target.
    """

    MAY_EGRESS = True

    def __init__(
        self,
        endpoint_url: str,
        model: str,
        *,
        api_key: str = "",
        projector: Optional[SyntheticTwinProjector] = None,
        ocr_provider: Optional[Callable[[bytes], Sequence[OcrTextBox]]] = None,
        require_zdr_header: bool = True,
        timeout: float = 10.0,
        max_image_dim: int = _DEFAULT_MAX_IMAGE_DIM,
        min_confidence: float = 0.5,
        healed_anchor_cache: Optional[HealedAnchorCache] = None,
        auto_cache_unverified: bool = False,
        use_som: bool = True,
        som_max_candidates: int = DEFAULT_MAX_SOM_CANDIDATES,
        client: Any = None,
    ) -> None:
        if not endpoint_url or not str(endpoint_url).strip():
            raise ValueError("ZdrVlmGrounder requires a non-empty endpoint_url")
        if not model or not str(model).strip():
            raise ValueError("ZdrVlmGrounder requires a non-empty model")
        if timeout <= 0:
            raise ValueError("ZdrVlmGrounder timeout must be positive")
        if max_image_dim <= 0:
            raise ValueError("ZdrVlmGrounder max_image_dim must be positive")
        if som_max_candidates <= 0:
            raise ValueError("ZdrVlmGrounder som_max_candidates must be positive")

        cleaned = endpoint_url.strip().rstrip("/")
        self._url = (
            cleaned
            if cleaned.endswith("/chat/completions")
            else f"{cleaned}/chat/completions"
        )
        self._model = model.strip()
        self._api_key = api_key.strip()
        self._projector = projector
        self._ocr_provider = ocr_provider
        self._require_zdr_header = bool(require_zdr_header)
        self._timeout = float(timeout)
        self._max_image_dim = int(max_image_dim)
        self._min_confidence = float(min_confidence)
        self._cache = healed_anchor_cache
        self._auto_cache_unverified = bool(auto_cache_unverified)
        self._use_som = bool(use_som)
        self._som_max_candidates = int(som_max_candidates)
        self._client = client
        self.stats = ZdrGrounderStats()
        self.last_mask_report: Optional[MaskReport] = None
        self.last_unmasked_reply: Optional[str] = None
        self.last_som_candidates: tuple[SomCandidate, ...] = ()

    def _request_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "X-Zero-Data-Retention": "true",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    @staticmethod
    def _has_zdr_confirmation(resp: Any) -> bool:
        """Check whether the server confirmed Zero Data Retention in headers."""
        headers = getattr(resp, "headers", None)
        if headers is None:
            return False
        for name in ("x-zero-data-retention", "x-zdr-enforced", "x-data-retention"):
            val = headers.get(name)
            if val is not None and str(val).strip().lower() in _ZDR_ACCEPTED_VALUES:
                return True
        return False

    def locate(
        self,
        screen_png: bytes,
        intent: str,
        ocr_text: Optional[str] = None,
    ) -> Optional[GrounderMatch]:
        """Locate ``intent`` on ``screen_png``, or return ``None`` to abstain.

        Never raises on network, encoding, masking, or response errors.
        """
        self.last_mask_report = None
        self.last_unmasked_reply = None
        self.last_som_candidates = ()

        # Look up a verified anchor first: a hit skips OCR, masking and egress.
        if self._cache is not None:
            try:
                cached = self._cache.get(intent, ocr_text, screen_png)
            except (OSError, ValueError, TypeError, KeyError, IndexError, ImportError):
                cached = None
            if cached is not None:
                self.stats.cache_hits += 1
                self.stats.resolved += 1
                return cached

        try:
            prepared_png = screen_png
            send_intent = intent
            send_ocr_text = ocr_text
            som_ocr_boxes: Optional[list[OcrTextBox]] = None

            # When a projector is active, mask PHI at native resolution BEFORE
            # downscaling or overlaying Set-of-Mark tags so OCR boxes align
            # with the original pixels and zero raw PHI can leak into overlays.
            if self._projector is not None:
                ocr_fn = self._ocr_provider or _default_ocr_provider
                raw_boxes = ocr_fn(screen_png)
                prepared_png, report = mask_screenshot_png(
                    screen_png, raw_boxes, self._projector
                )
                self.last_mask_report = report
                if report.raw_dossier_leaks > 0:
                    self.stats.abstentions += 1
                    return None
                send_intent, _ = self._projector.mask_text(intent)
                if ocr_text is not None:
                    send_ocr_text, _ = self._projector.mask_text(ocr_text)
                if self._projector.dossier_hits(
                    send_intent
                ) or self._projector.dossier_hits(send_ocr_text or ""):
                    self.stats.abstentions += 1
                    return None
                som_ocr_boxes = [
                    OcrTextBox(
                        text=self._projector.mask_text(box.text)[0],
                        region=box.region,
                        confidence=box.confidence,
                    )
                    for box in raw_boxes
                ]

            sent_png, scale, orig_dims, sent_dims = _downscale_png(
                prepared_png, self._max_image_dim
            )

            som_candidates: list[SomCandidate] = []
            som_active = False
            if self._use_som:
                if som_ocr_boxes is None:
                    if self._ocr_provider is not None:
                        som_ocr_boxes = list(self._ocr_provider(prepared_png))
                    else:
                        try:
                            som_ocr_boxes = list(_default_ocr_provider(prepared_png))
                        except (
                            ImportError,
                            OSError,
                            RuntimeError,
                            ValueError,
                            TypeError,
                        ):
                            som_ocr_boxes = []
                scaled_boxes = _scale_ocr_boxes(som_ocr_boxes, scale)
                som_candidates = propose_som_candidates(
                    sent_png,
                    ocr_boxes=scaled_boxes,
                    max_candidates=self._som_max_candidates,
                )
                self.last_som_candidates = tuple(som_candidates)
                if som_candidates:
                    outbound_png = render_som_overlay(sent_png, som_candidates)
                    prompt = build_som_prompt(
                        send_intent, send_ocr_text, len(som_candidates)
                    )
                    som_active = True
                else:
                    outbound_png = sent_png
                    prompt = _ZDR_PROMPT.format(
                        intent=send_intent,
                        ocr_text=send_ocr_text or "(none)",
                        width=sent_dims[0],
                        height=sent_dims[1],
                    )
            else:
                outbound_png = sent_png
                prompt = _ZDR_PROMPT.format(
                    intent=send_intent,
                    ocr_text=send_ocr_text or "(none)",
                    width=sent_dims[0],
                    height=sent_dims[1],
                )
        except Exception:
            self.stats.abstentions += 1
            return None

        try:
            image_b64 = base64.standard_b64encode(outbound_png).decode("utf-8")
            body = {
                "model": self._model,
                "max_tokens": 256,
                "temperature": 0.0,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:image/png;base64,{image_b64}"
                                },
                            },
                            {"type": "text", "text": prompt},
                        ],
                    }
                ],
            }
            self.stats.http_calls += 1
            data = self._post(body)
        except Exception:
            self.stats.abstentions += 1
            return None

        if data is None:
            self.stats.abstentions += 1
            return None

        raw_text = _openai_message_text(data)
        if not raw_text:
            self.stats.abstentions += 1
            return None

        if self._projector is not None:
            self.last_unmasked_reply = unmask_text(raw_text, self._projector)
        else:
            self.last_unmasked_reply = raw_text

        if som_active:
            match = parse_som_selection(
                raw_text,
                som_candidates,
                min_confidence=self._min_confidence,
            )
            if match is not None and scale != 1.0:
                match = _rescale_match(match, scale=scale, orig_dims=orig_dims)
        else:
            payload = _extract_json_object(raw_text)
            if payload is None:
                self.stats.abstentions += 1
                return None
            match = self._parse_match(
                payload, scale=scale, sent_dims=sent_dims, orig_dims=orig_dims
            )

        if match is None:
            self.stats.abstentions += 1
            return None

        if self._cache is not None and self._auto_cache_unverified:
            try:
                self._cache.put(intent, ocr_text, screen_png, match)
            except (OSError, ValueError, TypeError, ImportError):
                pass

        self.stats.resolved += 1
        return match

    def record_verified_anchor(
        self,
        screen_png: bytes,
        intent: str,
        match: GrounderMatch,
        *,
        ocr_text: Optional[str] = None,
    ) -> bool:
        """Commit a post-action-verified match to the attached anchor cache.

        Call this only after post-action verification confirms that acting on
        ``match`` produced the expected state change. ``screen_png`` is the
        screen the match was located on; the crop around ``match.point`` becomes
        the anchor's fingerprint. Returns ``True`` if the anchor was stored, or
        ``False`` if no cache is attached, ``screen_png`` cannot be decoded, or
        the crop is too featureless to fingerprint.
        """
        if self._cache is None:
            return False
        try:
            return self._cache.put(intent, ocr_text, screen_png, match)
        except (OSError, ValueError, TypeError, ImportError):
            return False

    def _post(self, body: dict[str, Any]) -> Optional[dict[str, Any]]:
        headers = self._request_headers()
        try:
            if self._client is not None:
                resp = self._client.post(
                    self._url,
                    json=body,
                    headers=headers,
                    timeout=self._timeout,
                )
            else:
                resp = httpx.post(
                    self._url,
                    json=body,
                    headers=headers,
                    timeout=self._timeout,
                )
        except httpx.HTTPError:
            return None

        if getattr(resp, "status_code", None) != 200:
            return None
        if self._require_zdr_header and not self._has_zdr_confirmation(resp):
            return None
        try:
            parsed = resp.json()
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _parse_match(
        self,
        payload: dict[str, Any],
        *,
        scale: float,
        sent_dims: tuple[int, int],
        orig_dims: tuple[int, int],
    ) -> Optional[GrounderMatch]:
        x = payload.get("x")
        y = payload.get("y")
        if (
            isinstance(x, bool)
            or isinstance(y, bool)
            or not isinstance(x, (int, float))
            or not isinstance(y, (int, float))
            or not math.isfinite(x)
            or not math.isfinite(y)
        ):
            return None

        sent_w, sent_h = sent_dims
        if x < 0 or y < 0 or x >= sent_w or y >= sent_h:
            return None

        raw_conf = payload.get("confidence", 0.5)
        if (
            isinstance(raw_conf, bool)
            or not isinstance(raw_conf, (int, float))
            or not math.isfinite(raw_conf)
        ):
            return None
        confidence = float(raw_conf)
        if confidence < self._min_confidence or confidence > 1.0:
            return None

        orig_w, orig_h = orig_dims
        px = max(0, min(orig_w - 1, int(round(x / scale))))
        py = max(0, min(orig_h - 1, int(round(y / scale))))
        region: Region = (
            max(0, px - _REGION_HALF_W),
            max(0, py - _REGION_HALF_H),
            2 * _REGION_HALF_W,
            2 * _REGION_HALF_H,
        )
        point: Point = (px, py)
        return GrounderMatch(point=point, region=region, confidence=confidence)


def zdr_grounder_from_env(
    *,
    env: Optional[dict[str, str]] = None,
    projector: Optional[SyntheticTwinProjector] = None,
    ocr_provider: Optional[Callable[[bytes], Sequence[OcrTextBox]]] = None,
    healed_anchor_cache: Optional[HealedAnchorCache] = None,
    auto_cache_unverified: bool = False,
    use_som: Optional[bool] = None,
    som_max_candidates: int = DEFAULT_MAX_SOM_CANDIDATES,
) -> Optional[ZdrVlmGrounder]:
    """Build a :class:`ZdrVlmGrounder` from environment variables, or ``None``.

    Reads:
    - ``OPENADAPT_ZDR_VLM_URL`` (required; unset returns ``None``)
    - ``OPENADAPT_ZDR_VLM_MODEL`` (default ``gpt-4o``)
    - ``OPENADAPT_ZDR_VLM_API_KEY`` (optional bearer token)
    - ``OPENADAPT_ZDR_VLM_TIMEOUT`` (default ``10.0``)
    - ``OPENADAPT_ZDR_REQUIRE_HEADER`` (default ``1``; set ``0`` to disable)
    - ``OPENADAPT_ZDR_VLM_USE_SOM`` (default ``1``; set ``0`` to disable Set-of-Mark
      when ``use_som`` is not explicitly passed)
    """
    src = os.environ if env is None else env
    url = (src.get("OPENADAPT_ZDR_VLM_URL") or "").strip()
    if not url:
        return None
    model = (src.get("OPENADAPT_ZDR_VLM_MODEL") or "gpt-4o").strip()
    api_key = (src.get("OPENADAPT_ZDR_VLM_API_KEY") or "").strip()
    try:
        timeout = float(src.get("OPENADAPT_ZDR_VLM_TIMEOUT", "10.0"))
    except (TypeError, ValueError):
        timeout = 10.0
    req_hdr_raw = (src.get("OPENADAPT_ZDR_REQUIRE_HEADER") or "1").strip().lower()
    require_zdr = req_hdr_raw not in ("0", "false", "no")
    if use_som is None:
        som_raw = (src.get("OPENADAPT_ZDR_VLM_USE_SOM") or "1").strip().lower()
        resolved_use_som = som_raw not in ("0", "false", "no")
    else:
        resolved_use_som = bool(use_som)
    return ZdrVlmGrounder(
        endpoint_url=url,
        model=model,
        api_key=api_key,
        projector=projector,
        ocr_provider=ocr_provider,
        require_zdr_header=require_zdr,
        timeout=timeout,
        healed_anchor_cache=healed_anchor_cache,
        auto_cache_unverified=auto_cache_unverified,
        use_som=resolved_use_som,
        som_max_candidates=som_max_candidates,
    )
