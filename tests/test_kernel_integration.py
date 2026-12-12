"""Tests for openadapt-kernel wiring in the openadapt launcher and package."""

from __future__ import annotations

import builtins
import os
import subprocess
import sys
import tomllib
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

import openadapt
from openadapt import cli

ROOT = Path(__file__).resolve().parents[1]


def test_kernel_cli_works_on_python_314_without_flow_python_cap(monkeypatch):
    calls: list[list[str]] = []

    def fake_kernel_main(argv):
        calls.append(list(argv))
        return 0

    monkeypatch.setattr(cli, "_python_minor", lambda: (3, 14))
    monkeypatch.setattr(
        cli, "import_module", lambda name: SimpleNamespace(main=fake_kernel_main)
    )
    result = CliRunner().invoke(cli.main, ["kernel", "serve-mcp"])
    assert result.exit_code == 0, result.output
    assert calls == [["serve-mcp"]]


def test_kernel_cli_missing_package_prints_install_hint(monkeypatch):
    def missing(name):
        raise ModuleNotFoundError(name="openadapt_kernel")

    monkeypatch.setattr(cli, "import_module", missing)
    result = CliRunner().invoke(cli.main, ["kernel", "run"])
    assert result.exit_code == 2
    assert "openadapt-kernel is not installed" in result.output
    assert "pip install 'openadapt[kernel]'" in result.output


def test_kernel_help_without_package_names_the_extra(monkeypatch):
    def missing(name):
        raise ModuleNotFoundError(name="openadapt_kernel")

    monkeypatch.setattr(cli, "import_module", missing)
    result = CliRunner().invoke(cli.main, ["kernel", "--help"])
    assert result.exit_code == 0, result.output
    assert "pip install 'openadapt[kernel]'" in result.output


def test_openadapt_lazy_exports_kernel_symbols(monkeypatch):
    sentinel = object()
    fake_mod = types.ModuleType("openadapt_kernel")
    for name in (
        "CommitInterceptor",
        "ObligationLedger",
        "PortalPack",
        "ShadowObserver",
        "run_portal_pack",
    ):
        setattr(fake_mod, name, sentinel)
    monkeypatch.setitem(__import__("sys").modules, "openadapt_kernel", fake_mod)
    assert openadapt.ObligationLedger is sentinel
    assert openadapt.CommitInterceptor is sentinel
    assert openadapt.PortalPack is sentinel
    assert openadapt.ShadowObserver is sentinel
    assert openadapt.run_portal_pack is sentinel


def test_openadapt_lazy_export_missing_kernel_raises_helpful_error(monkeypatch):
    monkeypatch.delitem(__import__("sys").modules, "openadapt_kernel", raising=False)
    real_import = builtins.__import__

    def block_kernel(name, *args, **kwargs):
        if name == "openadapt_kernel" or name.startswith("openadapt_kernel."):
            raise ImportError("No module named 'openadapt_kernel'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", block_kernel)
    with pytest.raises(ImportError, match="requires openadapt-kernel") as excinfo:
        getattr(openadapt, "ObligationLedger")
    assert "pip install 'openadapt[kernel]'" in str(excinfo.value)


def test_legacy_plan_and_proxy_help_point_to_openadapt_kernel(monkeypatch):
    monkeypatch.setattr(cli, "_python_minor", lambda: cli._SUPPORTED_PYTHON[1])
    for cmd in ("plan", "proxy"):
        help_text = cli.main.commands[cmd].help or ""
        assert "openadapt kernel" in help_text


# Runs in a fresh interpreter whose import system refuses `openadapt_kernel`,
# so it holds even where the kernel is installed or on PYTHONPATH.
_WITHOUT_KERNEL = r"""
import importlib.abc
import sys


class _NoKernel(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "openadapt_kernel" or name.startswith("openadapt_kernel."):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return None


sys.meta_path.insert(0, _NoKernel())
for loaded in [m for m in sys.modules if m.split(".")[0] == "openadapt_kernel"]:
    del sys.modules[loaded]

import openadapt
from openadapt import cli

assert "openadapt_kernel" not in sys.modules
try:
    openadapt.ObligationLedger
except ImportError as exc:
    print("EXPORT:", exc)
else:
    raise SystemExit("ObligationLedger imported without openadapt-kernel")

for argv in (["--help"], ["kernel", "run"], ["kernel", "--help"]):
    try:
        cli.main(argv, prog_name="openadapt")
    except SystemExit as exc:
        print("EXIT", " ".join(argv), exc.code)
"""


def test_launcher_imports_and_runs_without_kernel_installed(tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT), *filter(None, [env.get("PYTHONPATH")])]
    )
    result = subprocess.run(
        [sys.executable, "-c", _WITHOUT_KERNEL],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
        timeout=120,
    )
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "EXIT --help 0" in out
    assert "EXIT kernel run 2" in out
    assert "EXIT kernel --help 0" in out
    assert "openadapt-kernel is not installed" in out
    assert out.count("pip install 'openadapt[kernel]'") >= 3, out
    assert "Traceback" not in out, out


def test_kernel_is_an_opt_in_capped_extra():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    base = [Requirement(spec) for spec in project["dependencies"]]
    assert "openadapt-kernel" not in {canonicalize_name(r.name) for r in base}
    extras = project["optional-dependencies"]
    (kernel,) = [Requirement(spec) for spec in extras["kernel"]]
    assert canonicalize_name(kernel.name) == "openadapt-kernel"
    assert str(kernel.specifier) == "<0.3,>=0.2.0"
    # Bundles stay opt-out of the alpha too.
    for name in ("all", "core"):
        assert not any("kernel" in spec for spec in extras[name]), name
