"""Build the RapidOCR engine from whichever distribution this Python installs.

Python 3.11 and 3.12 install ``rapidocr-onnxruntime`` 1.4.4, the engine every
recorded identity and dense-surface measurement used. Its newest release
declares ``Requires-Python <3.13``, so Python 3.13 and newer install
``rapidocr`` 3.8.4 instead: the same project's later release, which ships
byte-identical PP-OCRv4 detection, direction and recognition models and the
same default thresholds. Its result object and inference sessions differ, so
:class:`Rapidocr3Engine` gives it the 1.x call shape the OCR module reads.

Before building that engine, the model files are checked against the SHA-256
of the 1.4.4 models; a different file stops with an error instead of reading
the screen with an unreviewed model. The models load from explicit paths, so
the engine never takes its download branch.
"""

from __future__ import annotations

import hashlib
import importlib
import os
import sys
from pathlib import Path
from typing import Any, Optional

#: PP-OCRv4 models shipped in rapidocr-onnxruntime 1.4.4, by stage: the file
#: name inside rapidocr 3.8.4's ``models`` directory and its SHA-256.
_V4_MODELS = {
    "Det": (
        "ch_PP-OCRv4_det_mobile.onnx",
        "d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9",
    ),
    "Cls": (
        "ch_ppocr_mobile_v2.0_cls_mobile.onnx",
        "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c",
    ),
    "Rec": (
        "ch_PP-OCRv4_rec_mobile.onnx",
        "48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b",
    ),
}


#: Distribution and module name pairs; the 1.x engine first.
_ENGINES = (("rapidocr-onnxruntime", "rapidocr_onnxruntime"), ("rapidocr", "rapidocr"))

#: Module names whose absence means no engine is installed, as opposed to an
#: installed engine missing one of its own dependencies.
ENGINE_MODULES = frozenset(module for _, module in _ENGINES)


def _candidates() -> tuple[tuple[str, str], ...]:
    """Return the engines in the order this Python's ``vision`` extra pins them.

    Matches the ``python_version`` markers in pyproject.toml: 3.13 and newer
    install ``rapidocr``, older Pythons ``rapidocr-onnxruntime``.
    """
    return _ENGINES[::-1] if sys.version_info >= (3, 13) else _ENGINES


def distribution() -> str:
    """Return the installed RapidOCR distribution the engine will use.

    The distribution this Python's ``vision`` extra pins wins: an environment
    upgraded from 3.12 to 3.13 that still has ``rapidocr-onnxruntime`` uses
    ``rapidocr``, and the reverse on 3.12.

    Raises:
        ModuleNotFoundError: Neither distribution is installed. ``name`` is
            the preferred module so the CLI's vision hint names the extra. An
            installed engine missing a dependency raises that module's error.
    """
    candidates = _candidates()
    for dist, module in candidates:
        try:
            importlib.import_module(module)
        except ModuleNotFoundError as exc:
            if exc.name != module:
                raise
            continue
        return dist
    module = candidates[0][1]
    raise ModuleNotFoundError(f"No module named '{module}'", name=module)


def create_engine(threads: Optional[int] = None) -> Any:
    """Return a RapidOCR engine whose ``engine(img)`` gives ``(result, elapse)``.

    Args:
        threads: onnxruntime intra-op threads; None keeps its default.
    """
    if distribution() == "rapidocr-onnxruntime":
        from rapidocr_onnxruntime import RapidOCR

        return RapidOCR(intra_op_num_threads=threads) if threads else RapidOCR()
    return Rapidocr3Engine(threads)


def engine_distribution(engine: Any) -> str:
    """Return the distribution that built ``engine``."""
    return "rapidocr" if isinstance(engine, Rapidocr3Engine) else "rapidocr-onnxruntime"


def threads_from_env() -> Optional[int]:
    """Return ``OPENADAPT_FLOW_OCR_THREADS`` as an int, or None when unset."""
    threads = os.environ.get("OPENADAPT_FLOW_OCR_THREADS")
    return int(threads) if threads else None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class Rapidocr3Engine:
    """rapidocr 3.x on the PP-OCRv4 models, with the 1.x call shape."""

    def __init__(self, threads: Optional[int] = None) -> None:
        import rapidocr
        from rapidocr import RapidOCR

        models = Path(rapidocr.__file__).resolve().parent / "models"
        params: dict[str, Any] = {"Global.log_level": "critical"}
        self.model_sha256: dict[str, str] = {}
        for stage, (name, expected) in _V4_MODELS.items():
            path = models / name
            found = _sha256(path) if path.is_file() else "missing"
            if found != expected:
                raise RuntimeError(
                    f"RapidOCR model {path} is not the PP-OCRv4 model OpenAdapt "
                    f"checks against (sha256 {found}, expected {expected}). "
                    "Install the pinned version: pip install 'openadapt-flow[vision]'"
                )
            params[f"{stage}.model_path"] = str(path)
            self.model_sha256[stage] = found
        if threads:
            params["EngineConfig.onnxruntime.intra_op_num_threads"] = int(threads)
        self.engine = RapidOCR(params=params)

    def __call__(self, img: Any) -> tuple[Optional[list[list[Any]]], float]:
        out = self.engine(img)
        if out.boxes is None or out.txts is None or out.scores is None:
            return None, float(out.elapse or 0.0)
        result = [
            [box.tolist(), text, float(score)]
            for box, text, score in zip(out.boxes, out.txts, out.scores)
        ]
        return result, float(out.elapse or 0.0)
