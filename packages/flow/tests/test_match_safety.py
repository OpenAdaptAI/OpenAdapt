"""Safety regressions for the shared governed-replay template matcher."""

from __future__ import annotations

import gc
import io
import weakref

import numpy as np
import pytest
from PIL import Image

from openadapt_flow.vision import imgops, match


def _png(array: np.ndarray) -> bytes:
    out = io.BytesIO()
    Image.fromarray(array).save(out, format="PNG")
    return out.getvalue()


@pytest.fixture(params=["numpy", "cv2"])
def backend(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "cv2":
        pytest.importorskip("cv2")
    monkeypatch.setenv(imgops.IMAGE_OPS_ENV, request.param)
    return request.param


@pytest.mark.parametrize("in_memory", [False, True])
def test_resized_target_beats_near_perfect_native_decoy(
    backend: str, in_memory: bool
) -> None:
    # The exact 0.85x target and slightly degraded native-scale neighbor are
    # different rows. A 0.995 native-scale early exit used to select the latter.
    rng = np.random.default_rng(307)
    template = rng.integers(24, 230, size=(20, 24), dtype=np.uint8)
    resized = imgops.resize_area(template, 20, 17)
    decoy = (
        template.astype(np.int16)
        + rng.integers(-5, 6, size=template.shape, dtype=np.int16)
    ).astype(np.uint8)
    screen = rng.integers(24, 230, size=(80, 86), dtype=np.uint8)
    screen[18:35, 20:40] = resized
    screen[52:72, 22:46] = decoy
    screen_png, template_png = _png(screen), _png(template)

    native = match.find_template(screen_png, template_png, scales=(1.0,))
    assert native is not None
    assert native.region == (22, 52, 24, 20)
    assert 0.995 <= native.confidence < 1.0

    if in_memory:
        result = match.find_template_image(
            Image.fromarray(screen), template_png, prefer_near=(20, 18)
        )
    else:
        result = match.find_template(screen_png, template_png, prefer_near=(20, 18))
    assert result is not None
    assert result.region == (20, 18, 20, 17)
    assert result.confidence > native.confidence


def test_decoded_template_not_retained_between_calls(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No process-global raw-image keys or decoded arrays may survive a match.
    # Exercise distinct image bytes twice on both entry points; the weak refs
    # test the actual lifetime of decoded arrays rather than an implementation
    # detail such as the name of the old cache.
    rng = np.random.default_rng(813)
    images = [rng.integers(0, 256, (18, 20), dtype=np.uint8) for _ in range(2)]
    refs: list[weakref.ReferenceType[np.ndarray]] = []
    decode = match._decode_gray

    def tracked(png: bytes) -> np.ndarray:
        array = decode(png)
        refs.append(weakref.ref(array))
        return array

    monkeypatch.setattr(match, "_decode_gray", tracked)
    for template in images:
        png = _png(template)
        assert match.find_template(png, png, scales=(1.0,)) is not None
        assert (
            match.find_template_image(Image.fromarray(template), png, scales=(1.0,))
            is not None
        )
    gc.collect()
    assert all(ref() is None for ref in refs)
    assert len(refs) == 6
