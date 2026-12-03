"""RapidOCR on Python 3.11-3.12 (rapidocr-onnxruntime) and 3.13+ (rapidocr 3.8)."""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement

from openadapt_flow.vision import rapidocr_engine

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def _vision_requirements() -> list[Requirement]:
    project = tomllib.loads(PYPROJECT.read_text())["project"]
    return [Requirement(item) for item in project["optional-dependencies"]["vision"]]


@pytest.mark.parametrize("python", ["3.11", "3.12", "3.13", "3.14"])
def test_vision_extra_installs_exactly_one_rapidocr(python: str) -> None:
    environment = {"python_version": python, "python_full_version": f"{python}.0"}
    names = {
        req.name
        for req in _vision_requirements()
        if req.marker is None or req.marker.evaluate(environment)
    }
    expected = "rapidocr-onnxruntime" if python < "3.13" else "rapidocr"
    assert names & {"rapidocr-onnxruntime", "rapidocr"} == {expected}
    assert "onnxruntime" in names or expected == "rapidocr-onnxruntime"


def test_rapidocr_3_is_pinned_to_the_pp_ocrv4_releases() -> None:
    (rapidocr,) = [r for r in _vision_requirements() if r.name == "rapidocr"]
    assert "3.8.4" in rapidocr.specifier
    assert "3.9.0" not in rapidocr.specifier


def test_neither_distribution_names_the_vision_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", None)
    monkeypatch.setitem(sys.modules, "rapidocr", None)
    with pytest.raises(ModuleNotFoundError) as caught:
        rapidocr_engine.distribution()
    # The CLI's vision hint matches on this name and prints the install command.
    assert caught.value.name == "rapidocr_onnxruntime"


def _require_rapidocr_3() -> None:
    pytest.importorskip("rapidocr", reason="rapidocr 3.x is the Python 3.13+ engine")


def test_rapidocr_3_engine_has_the_1x_call_shape() -> None:
    _require_rapidocr_3()
    import numpy as np

    engine = rapidocr_engine.Rapidocr3Engine()
    blank = np.full((64, 256, 3), 255, dtype=np.uint8)
    result, elapse = engine(blank)
    assert result is None or result == []
    assert isinstance(elapse, float)
    assert sorted(engine.model_sha256) == ["Cls", "Det", "Rec"]


def test_rapidocr_3_engine_refuses_an_unreviewed_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_rapidocr_3()
    name, _digest = rapidocr_engine._V4_MODELS["Rec"]
    monkeypatch.setitem(rapidocr_engine._V4_MODELS, "Rec", (name, "0" * 64))
    with pytest.raises(RuntimeError, match="not the PP-OCRv4 model"):
        rapidocr_engine.Rapidocr3Engine()


def test_rapidocr_3_contract_names_its_distribution_and_models() -> None:
    _require_rapidocr_3()
    from openadapt_flow.vision import _rapidocr_contract

    contract = _rapidocr_contract(rapidocr_engine.Rapidocr3Engine())
    assert contract["type"] == "rapidocr.main.RapidOCR"
    assert contract["model_sha256"] == {
        stage: digest for stage, (_name, digest) in rapidocr_engine._V4_MODELS.items()
    }
