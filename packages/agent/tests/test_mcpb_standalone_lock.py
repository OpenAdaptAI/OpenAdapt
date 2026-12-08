"""The MCPB bundle must install on its own, with no monorepo beside it.

The bundle ships this directory's `pyproject.toml` and `uv.lock`, and the
client runs `uv` on them. A `[tool.uv.sources]` entry such as
`openadapt-flow = { path = "../flow", editable = true }` locks Flow from a
sibling checkout that the bundle does not have, so the server failed to start.
These tests copy only the bundle files into an empty directory and check the
lock there.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 CI
    import tomli as tomllib

REPO_ROOT = Path(__file__).resolve().parents[1]
BUNDLE_FILES = ("pyproject.toml", "uv.lock", "README.md", "manifest.json", "LICENSE")
BUNDLE_SOURCE = Path("src") / "openadapt_agent"


def _load_checker():
    spec = importlib.util.spec_from_file_location(
        "check_mcpb", REPO_ROOT / "scripts" / "check_mcpb.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split(".")[:3])


@pytest.fixture
def bundle(tmp_path: Path) -> Path:
    root = tmp_path / "isolated" / "openadapt-agent"
    root.mkdir(parents=True)
    for name in BUNDLE_FILES:
        shutil.copy2(REPO_ROOT / name, root / name)
    shutil.copytree(
        REPO_ROOT / BUNDLE_SOURCE,
        root / BUNDLE_SOURCE,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    assert not (root.parent / "flow").exists()
    return root


def test_bundle_pyproject_has_no_local_sources(bundle: Path) -> None:
    pyproject = tomllib.loads((bundle / "pyproject.toml").read_text(encoding="utf-8"))
    assert "sources" not in pyproject.get("tool", {}).get("uv", {})


def test_bundle_lock_takes_every_dependency_from_pypi(bundle: Path) -> None:
    lock = tomllib.loads((bundle / "uv.lock").read_text(encoding="utf-8"))
    assert _load_checker().local_lock_sources(lock) == []

    flow = [p for p in lock["package"] if p["name"] == "openadapt-flow"]
    assert len(flow) == 1
    assert flow[0]["source"] == {"registry": "https://pypi.org/simple"}
    # 4.2.0 is the first Flow that installs on Python 3.13 and 3.14.
    assert _version(flow[0]["version"]) >= (4, 2, 0)


def test_checker_rejects_a_lock_with_a_local_flow() -> None:
    lock = {
        "package": [
            {"name": "openadapt-agent", "source": {"editable": "."}},
            {"name": "openadapt-flow", "source": {"editable": "../flow"}},
            {"name": "mcp", "source": {"registry": "https://pypi.org/simple"}},
            {"name": "local-wheel", "source": {"path": "../dist/local.whl"}},
        ]
    }
    assert _load_checker().local_lock_sources(lock) == ["local-wheel", "openadapt-flow"]


def test_packed_bundle_passes_the_release_check(bundle: Path, tmp_path: Path) -> None:
    archive = tmp_path / "openadapt-agent.mcpb"
    with zipfile.ZipFile(archive, "w") as packed:
        for path in sorted(bundle.rglob("*")):
            if path.is_file():
                packed.write(path, path.relative_to(bundle).as_posix())
    _load_checker().check(archive)


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")
def test_bundle_lock_is_current_offline(bundle: Path, tmp_path: Path) -> None:
    # An empty cache and --offline: the check reads only the copied files, so
    # it passes in offline CI and fails if the lock needs anything outside them.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("UV_", "VIRTUAL_ENV"))
    }
    env["UV_CACHE_DIR"] = str(tmp_path / "uv-cache")
    result = subprocess.run(
        ["uv", "lock", "--check", "--offline"],
        cwd=bundle,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
