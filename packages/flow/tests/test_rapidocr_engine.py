"""RapidOCR on Python 3.11-3.12 (rapidocr-onnxruntime) and 3.13+ (rapidocr 3.8)."""

from __future__ import annotations

import builtins
import sys
import tomllib
import types
from pathlib import Path
from typing import Any

import pytest
from packaging.requirements import Requirement

from openadapt_flow.vision import rapidocr_engine
from openadapt_flow.vision_hint import VISION_MODULES
from tests._ocr_support import require_ocr_engine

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


@pytest.mark.parametrize(
    ("version", "module"),
    [((3, 12), "rapidocr_onnxruntime"), ((3, 13), "rapidocr")],
)
def test_neither_distribution_names_the_vision_module(
    monkeypatch: pytest.MonkeyPatch, version: tuple[int, int], module: str
) -> None:
    monkeypatch.setattr(rapidocr_engine.sys, "version_info", version)
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", None)
    monkeypatch.setitem(sys.modules, "rapidocr", None)
    with pytest.raises(ModuleNotFoundError) as caught:
        rapidocr_engine.distribution()
    # The CLI's vision hint matches on this name and prints the install command.
    assert caught.value.name == module
    assert module in VISION_MODULES


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ((3, 11), "rapidocr-onnxruntime"),
        ((3, 12), "rapidocr-onnxruntime"),
        ((3, 13), "rapidocr"),
        ((3, 14), "rapidocr"),
    ],
)
def test_both_installed_picks_the_engine_this_python_pins(
    monkeypatch: pytest.MonkeyPatch, version: tuple[int, int], expected: str
) -> None:
    # An environment upgraded to 3.13 can still hold rapidocr-onnxruntime.
    monkeypatch.setattr(rapidocr_engine.sys, "version_info", version)
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", types.ModuleType("x"))
    monkeypatch.setitem(sys.modules, "rapidocr", types.ModuleType("y"))
    assert rapidocr_engine.distribution() == expected


@pytest.mark.parametrize(
    ("version", "present", "missing"),
    [
        ((3, 13), "rapidocr_onnxruntime", "rapidocr"),
        ((3, 12), "rapidocr", "rapidocr_onnxruntime"),
    ],
)
def test_only_the_other_engine_installed_gives_no_engine(
    monkeypatch: pytest.MonkeyPatch,
    version: tuple[int, int],
    present: str,
    missing: str,
) -> None:
    # On 3.13+ a leftover rapidocr-onnxruntime 1.4.4 must never read the screen.
    monkeypatch.setattr(rapidocr_engine.sys, "version_info", version)
    monkeypatch.setitem(sys.modules, present, types.ModuleType(present))
    monkeypatch.setitem(sys.modules, missing, None)
    for call in (rapidocr_engine.distribution, rapidocr_engine.create_engine):
        with pytest.raises(ModuleNotFoundError) as caught:
            call()
        assert caught.value.name == missing


@pytest.mark.parametrize(
    ("version", "module"), [((3, 12), "rapidocr_onnxruntime"), ((3, 13), "rapidocr")]
)
def test_a_broken_engine_install_raises_instead_of_reporting_none(
    monkeypatch: pytest.MonkeyPatch, version: tuple[int, int], module: str
) -> None:
    real_import = builtins.__import__

    def broken(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == module:
            raise ModuleNotFoundError("No module named 'omegaconf'", name="omegaconf")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(rapidocr_engine.sys, "version_info", version)
    monkeypatch.delitem(sys.modules, module, raising=False)
    monkeypatch.setattr(builtins, "__import__", broken)
    with pytest.raises(ModuleNotFoundError) as caught:
        rapidocr_engine.distribution()
    assert caught.value.name == "omegaconf"
    # The test helper must not turn it into a skip either.
    with pytest.raises(ModuleNotFoundError):
        require_ocr_engine()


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


def test_rapidocr_3_contract_reports_the_engine_in_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_rapidocr_3()
    from openadapt_flow.vision import ocr as ocr_module
    from openadapt_flow.vision import program_predicate_contract

    monkeypatch.setattr(
        sys.modules[ocr_module.__module__], "_engine", rapidocr_engine.Rapidocr3Engine()
    )
    # Even when the 1.x distribution imports too, the backend is the one used.
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", types.ModuleType("x"))
    assert program_predicate_contract()["ocr_backend"] == "rapidocr"


@pytest.mark.parametrize("distribution", ["rapidocr", "rapidocr-onnxruntime"])
def test_evaluator_contract_changes_with_the_ocr_release(
    monkeypatch: pytest.MonkeyPatch, distribution: str
) -> None:
    import importlib.metadata

    from openadapt_flow.runtime import program_predicates

    real_version = importlib.metadata.version

    def contract() -> str:
        program_predicates._evaluator_contract_for_implementation.cache_clear()
        return program_predicates._evaluator_contract_for_implementation(object)

    before = contract()

    def patched(name: str) -> str:
        return "99.0.0" if name == distribution else real_version(name)

    monkeypatch.setattr(importlib.metadata, "version", patched)
    try:
        assert contract() != before
    finally:
        program_predicates._evaluator_contract_for_implementation.cache_clear()
