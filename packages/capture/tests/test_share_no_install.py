"""Sharing never installs software at run time.

Without magic-wormhole, ``capture share`` prints how to install the
``share`` extra (``magic-wormhole>=0.17.0``), runs nothing (no ``pip``), and
the CLI exits nonzero.
"""

from __future__ import annotations

import sys

import pytest

from openadapt_capture import cli, share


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


@pytest.mark.parametrize(
    "argv",
    [
        ["share", "send", "{rec}"],
        ["share", "receive", "7-example-code", "{out}"],
    ],
)
def test_cli_exits_nonzero_without_wormhole(tmp_path, monkeypatch, no_wormhole, capsys, argv):
    rec = tmp_path / "recording"
    rec.mkdir()
    (rec / "notes.txt").write_text("synthetic", encoding="utf-8")
    args = [a.format(rec=rec, out=tmp_path / "out") for a in argv]
    monkeypatch.setattr(sys, "argv", ["capture", *args])

    with pytest.raises(SystemExit) as exited:
        cli.main()

    assert exited.value.code not in (0, None)
    assert no_wormhole == []
    assert "openadapt-capture[share]" in capsys.readouterr().out
