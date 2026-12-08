"""Skip a test when no RapidOCR distribution is installed.

Python 3.11 and 3.12 install ``rapidocr-onnxruntime``; 3.13 and newer install
``rapidocr`` (see ``openadapt_flow.vision.rapidocr_engine``). Guarding on
``rapidocr_onnxruntime`` alone would skip every real-OCR test on 3.13+.
"""

from __future__ import annotations

import pytest


def require_ocr_engine() -> str:
    """Return the installed distribution, or skip the calling test or module.

    Only a missing engine skips. An installed engine that cannot import one
    of its own dependencies is a broken install and fails the test.
    """
    from openadapt_flow.vision.rapidocr_engine import ENGINE_MODULES, distribution

    try:
        return distribution()
    except ModuleNotFoundError as exc:
        if exc.name not in ENGINE_MODULES:
            raise
        pytest.skip("no RapidOCR distribution installed", allow_module_level=True)
