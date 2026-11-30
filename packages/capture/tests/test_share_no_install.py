"""Sharing never installs software at run time.

Without magic-wormhole, ``capture share`` prints how to install the pinned
``share`` extra and stops. It must not run ``pip`` or anything else.
"""

from __future__ import annotations

import pytest

from openadapt_capture import share


@pytest.fixture
def no_wormhole(monkeypatch):
    calls: list[list[str]] = []

    def forbidden_run(cmd, *args, **kwargs):
        calls.append(list(cmd))
        raise AssertionError(f"share ran a subprocess: {cmd!r}")

    monkeypatch.setattr(share, "_find_wormhole", lambda: None)
    monkeypatch.setattr(share.subprocess, "run", forbidden_run)
    return calls


def test_missing_wormhole_prints_the_extra_and_installs_nothing(no_wormhole, capsys):
    assert share._ensure_wormhole() is None
    assert no_wormhole == []
    out = capsys.readouterr().out
    assert "magic-wormhole is not installed" in out
    assert "pip install 'openadapt-capture[share]'" in out
    assert not hasattr(share, "_install_wormhole")


def test_send_and_receive_stop_without_wormhole(tmp_path, no_wormhole, capsys):
    rec = tmp_path / "recording"
    rec.mkdir()
    (rec / "notes.txt").write_text("synthetic", encoding="utf-8")

    assert share.send(str(rec)) is None
    assert share.receive("7-example-code", str(tmp_path / "out")) is None
    assert no_wormhole == []
    assert not (tmp_path / "out").exists()
    assert capsys.readouterr().out.count("openadapt-capture[share]") == 2
