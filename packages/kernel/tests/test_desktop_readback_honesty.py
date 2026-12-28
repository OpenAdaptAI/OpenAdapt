"""A driver's read-back is an observation of the screen, never an echo of what it wrote."""

from __future__ import annotations

import sys

import pytest

from openadapt_kernel import ScreenReadback
from openadapt_kernel.desktop_driver import (
    CitrixBoxGraphDriver,
    DesktopControlAction,
    MacOSAXDriver,
    get_desktop_driver,
)
from openadapt_kernel.stateful_twin import A11yNodeSpec


def _nodes() -> list[A11yNodeSpec]:
    return [
        A11yNodeSpec("fld_a", "Edit", "Alpha", value="initial", bbox=(10, 20, 200, 30), platform="citrix_box"),
        A11yNodeSpec("fld_b", "Edit", "Beta", bbox=(10, 60, 200, 30), platform="citrix_box"),
        A11yNodeSpec("chk", "CheckBox", "Agree", bbox=(10, 100, 20, 20), platform="citrix_box"),
    ]


def _fill(driver: CitrixBoxGraphDriver, node_id: str, value: str):
    return driver.invoke_control(DesktopControlAction("fill", target_node_id=node_id, value=value))


def test_write_without_screen_reader_never_reads_back_as_written() -> None:
    driver = CitrixBoxGraphDriver(nodes=_nodes())
    result = _fill(driver, "fld_a", "typed value")

    assert result.ok is True
    assert result.readback_observed is False
    assert result.readback_value == ""
    assert result.readback_provenance == "unobserved"
    assert "readback_no_screen_reader" in result.detail

    seen = driver.read_back("fld_a")
    assert isinstance(seen, ScreenReadback)
    assert seen.observed is False
    assert seen.provenance == "unobserved"
    assert seen.detail == "no_screen_reader"
    # The cached write must not pass any comparison a caller might make.
    assert seen != "typed value"
    assert not (seen == "typed value")
    assert seen != ""
    assert not seen
    assert seen.matches("typed value") is False
    assert seen.matches("") is False
    assert seen.matches("initial") is False
    assert "typed value" not in str(seen)
    assert "typed value" not in repr(seen)


@pytest.mark.parametrize("node_id", ["fld_a", "fld_b", "chk", "missing"])
def test_no_node_reads_back_from_memory(node_id: str) -> None:
    driver = CitrixBoxGraphDriver(nodes=_nodes())
    for target in ("fld_a", "fld_b"):
        _fill(driver, target, "written")
    driver.invoke_control(DesktopControlAction("toggle", target_node_id="chk"))
    seen = driver.read_back(node_id)
    assert seen.observed is False
    assert seen.value == ""
    assert not seen.matches("written") and not seen.matches("true") and not seen.matches("initial")


def test_screen_reader_value_wins_over_the_cached_write() -> None:
    # The remote session dropped the keystrokes: the screen still shows the old value.
    calls: list[tuple[str, tuple[int, int, int, int]]] = []

    def reader(node_id: str, bbox: tuple[int, int, int, int]) -> str:
        calls.append((node_id, bbox))
        return "initial"

    driver = CitrixBoxGraphDriver(nodes=_nodes(), screen_reader=reader)
    result = _fill(driver, "fld_a", "typed value")

    assert driver.intended_value("fld_a") == "typed value"
    assert result.readback_observed is True
    assert result.readback_value == "initial"
    assert result.readback_provenance == "screen_reader"

    seen = driver.read_back("fld_a")
    assert seen.observed is True
    assert seen.value == "initial"
    assert seen.provenance == "screen_reader"
    assert seen.matches("initial") is True
    assert seen.matches("typed value") is False
    # The reader is asked about the control's place on screen, not handed a value.
    assert calls and all(call == ("fld_a", (10, 20, 200, 30)) for call in calls)


def test_screen_reader_that_confirms_the_write_is_reported_with_provenance() -> None:
    screen: dict[str, str] = {}
    driver = CitrixBoxGraphDriver(nodes=_nodes(), screen_reader=lambda node_id, _bbox: screen.get(node_id))

    # Before the screen shows anything, the reader has no value: unobserved, not "".
    result = _fill(driver, "fld_b", "ABC-1")
    assert result.readback_observed is False
    assert driver.read_back("fld_b").detail == "screen_reader_no_value"

    screen["fld_b"] = "ABC-1"
    seen = driver.read_back("fld_b")
    assert seen.observed and seen.matches("ABC-1") and bool(seen)
    assert str(seen) == "ABC-1"

    # An observed empty field is an observation, and differs from the write.
    screen["fld_b"] = ""
    empty = driver.read_back("fld_b")
    assert empty.observed is True and empty.matches("") and not empty.matches("ABC-1")


def test_failing_or_misbehaving_screen_reader_is_unobserved_not_a_match() -> None:
    def broken(_node_id: str, _bbox: tuple[int, int, int, int]) -> str:
        raise RuntimeError("frame grab failed")

    driver = CitrixBoxGraphDriver(nodes=_nodes(), screen_reader=broken)
    result = _fill(driver, "fld_a", "typed value")
    assert result.ok is True and result.readback_observed is False and result.readback_value == ""
    seen = driver.read_back("fld_a")
    assert seen.observed is False
    assert seen.detail == "screen_reader_error:RuntimeError"
    assert "frame grab failed" not in str(seen)

    for bad in (None, 123, b"typed value", ["typed value"]):
        odd = CitrixBoxGraphDriver(nodes=_nodes(), screen_reader=lambda _n, _b, bad=bad: bad)  # type: ignore[arg-type,return-value]
        _fill(odd, "fld_a", "typed value")
        assert odd.read_back("fld_a").observed is False

    missing = driver.read_back("nope")
    assert missing.observed is False and missing.detail == "node_not_found"


def test_factory_passes_the_screen_reader_through() -> None:
    driver = get_desktop_driver("citrix_box", nodes=_nodes(), screen_reader=lambda _n, _b: "on screen")
    assert isinstance(driver, CitrixBoxGraphDriver)
    assert driver.read_back("fld_a").matches("on screen")


def test_macos_driver_does_not_report_the_requested_value_as_read_back() -> None:
    driver = MacOSAXDriver(app_name="Any App")
    if sys.platform != "darwin":
        pytest.skip("MacOSAXDriver refuses to run off macOS")
    result = driver.invoke_control(DesktopControlAction("fill", target_node_id="field", value="typed value"))
    assert result.readback_value == ""
    assert result.readback_observed is False
    seen = driver.read_back("field")
    assert seen.observed is False
    assert not seen.matches("typed value")
    assert seen != "Any App"
