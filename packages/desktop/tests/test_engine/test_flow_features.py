"""Optional Flow modules: real names in this checkout, plain words without them."""

from __future__ import annotations

import os

import pytest

from openadapt_desktop import flow_features
from openadapt_desktop.flow_features import OPTIONAL_MODULES, FlowFeatureUnavailable, flow_feature


@pytest.mark.parametrize("name", sorted(OPTIONAL_MODULES))
def test_every_optional_module_exists_in_this_checkout(name: str) -> None:
    try:
        flow_feature(name)
    except FlowFeatureUnavailable:
        if os.environ.get("OPENADAPT_DESKTOP_FLOW_CONTRACT") == "source":
            raise
        pytest.skip("the installed Flow is the older pinned release")


def test_an_older_flow_is_a_plain_message(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(name: str) -> None:
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(flow_features.importlib, "import_module", missing)
    with pytest.raises(FlowFeatureUnavailable, match="needs a newer one"):
        flow_feature("voice_intent")


def test_a_module_missing_a_needed_name_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flow_features.importlib, "import_module", lambda name: object())
    with pytest.raises(FlowFeatureUnavailable):
        flow_feature("compiler.patch")
