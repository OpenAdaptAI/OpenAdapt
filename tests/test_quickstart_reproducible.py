"""The quickstart compiles its synthetic tutorial reproducibly.

OpenAdapt Cloud lists a published tutorial Seal only when its bundle digest is
pinned, so every quickstart must compile the same bundle. The quickstart
passes a constant ``reproducible_seed`` to the compiler for the bundled
tutorial; an older compiler without the keyword compiles as before.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("openadapt_flow.compiler.compile")


def _compile(tmp_path, monkeypatch):
    import openadapt_flow.compiler as compiler
    import openadapt_flow.tutorial as tutorial

    from openadapt.quickstart.engine import FlowEngine

    calls = []

    def fake_compile(recording_dir, bundle_dir, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(steps=[object()] * 6, name=kwargs["name"])

    monkeypatch.setattr(compiler, "compile_recording", fake_compile)
    monkeypatch.setattr(tutorial, "consequential_step", lambda workflow: None)
    monkeypatch.setattr(tutorial, "certify_tutorial", lambda workflow: None)
    assert FlowEngine(tmp_path, visible=False).compile() == 6
    return calls


def test_the_tutorial_compile_passes_the_reproducible_seed(tmp_path, monkeypatch):
    import openadapt_flow.compiler.compile as compile_module

    from openadapt.quickstart.engine import TUTORIAL_REPRODUCIBLE_SEED

    def new_inner(recording_dir, out_bundle_dir, *, name, reproducible_seed=None):
        raise AssertionError("not called")

    # Independent of the installed openadapt-flow version.
    monkeypatch.setattr(compile_module, "_compile_recording", new_inner)

    (kwargs,) = _compile(tmp_path, monkeypatch)
    assert kwargs["reproducible_seed"] == TUTORIAL_REPRODUCIBLE_SEED
    assert isinstance(TUTORIAL_REPRODUCIBLE_SEED, bytes) and TUTORIAL_REPRODUCIBLE_SEED


def test_an_older_compiler_without_the_keyword_still_compiles(tmp_path, monkeypatch):
    import openadapt_flow.compiler.compile as compile_module

    def old_inner(recording_dir, out_bundle_dir, *, name, mine_effects=False):
        raise AssertionError("not called")

    monkeypatch.setattr(compile_module, "_compile_recording", old_inner)
    (kwargs,) = _compile(tmp_path, monkeypatch)
    assert "reproducible_seed" not in kwargs
