"""The MCPB bundle must install on its own, with no monorepo beside it.

The bundle ships this directory's `pyproject.toml` and `uv.lock`, and the
client runs `uv` on them. A `[tool.uv.sources]` entry such as
`openadapt-flow = { path = "../flow", editable = true }` locks Flow from a
sibling checkout that the bundle does not have, so the server failed to start.
These tests copy only the bundle files into an empty directory and check the
lock there.
"""

from __future__ import annotations

import fnmatch
import importlib.util
import os
import re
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


def test_checker_rejects_a_non_pypi_registry() -> None:
    # A registry source is not enough: a wheel directory or a private index is
    # not what the client installs from.
    lock = {
        "package": [
            {"name": "openadapt-agent", "source": {"editable": "."}},
            {"name": "openadapt-flow", "source": {"registry": "file:///build/wheels"}},
            {"name": "evil", "source": {"registry": "https://evil.example/simple"}},
            {"name": "extra-key", "source": {"registry": "https://pypi.org/simple", "x": 1}},
            {"name": "mcp", "source": {"registry": "https://pypi.org/simple"}},
            {"name": "slash", "source": {"registry": "https://pypi.org/simple/"}},
            {"name": "double-slash", "source": {"registry": "https://pypi.org/simple//"}},
        ]
    }
    assert _load_checker().local_lock_sources(lock) == ["double-slash", "evil", "extra-key", "openadapt-flow"]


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


# The release workflow packs this whole directory with `mcpb pack .`, which
# applies its built-in excludes plus `.mcpbignore` (gitignore syntax). The
# tests below rebuild that file list offline from the real tree, so a file the
# packer would ship but the release check rejects (CHANGELOG.md was one) fails
# here rather than in the release job.
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"
# Copied from @anthropic-ai/mcpb 2.1.2 dist/node/files.js EXCLUDE_PATTERNS.
MCPB_DEFAULT_EXCLUDES = (
    ".DS_Store", "Thumbs.db", ".gitignore", ".git", ".mcpbignore", "*.log", ".env*",
    ".npm", ".npmrc", ".yarnrc", ".yarn", ".eslintrc", ".editorconfig", ".prettierrc",
    ".prettierignore", ".eslintignore", ".nycrc", ".babelrc", ".pnp.*",
    "node_modules/.cache", "node_modules/.bin", "*.map", ".env.local", ".env.*.local",
    "npm-debug.log*", "yarn-debug.log*", "yarn-error.log*", "package-lock.json",
    "yarn.lock", "*.mcpb", "*.d.ts", "*.tsbuildinfo", "tsconfig.json",
)  # fmt: skip


def _ignore_rules(patterns) -> list[tuple[str, bool, bool]]:
    """Parse the gitignore subset the packer files use: (glob, anchored, dir_only)."""
    rules = []
    for raw in patterns:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("!") or "**" in line.removeprefix("**/"):
            raise ValueError(f"extend _ignore_rules to cover {line!r}")
        dir_only = line.endswith("/")
        line = line.rstrip("/").removeprefix("**/")
        anchored = "/" in line
        rules.append((line.lstrip("/"), anchored, dir_only))
    return rules


def _ignored(relative: str, is_dir: bool, rules) -> bool:
    name = relative.rsplit("/", 1)[-1]
    return any(
        fnmatch.fnmatchcase(relative if anchored else name, glob) and (is_dir or not dir_only)
        for glob, anchored, dir_only in rules
    )


def _packed_files(root: Path) -> list[str]:
    """The files `mcpb pack root` would put in the bundle, without running it."""
    rules = _ignore_rules(
        [*MCPB_DEFAULT_EXCLUDES, *(root / ".mcpbignore").read_text(encoding="utf-8").splitlines()]
    )
    packed = []
    for directory, subdirs, files in os.walk(root):
        base = Path(directory).relative_to(root).as_posix()
        prefix = "" if base == "." else f"{base}/"
        subdirs[:] = sorted(d for d in subdirs if not _ignored(prefix + d, True, rules))
        packed.extend(prefix + f for f in files if not _ignored(prefix + f, False, rules))
    return sorted(packed)


def _zip(root: Path, names: list[str], archive: Path) -> Path:
    with zipfile.ZipFile(archive, "w") as packed:
        for name in names:
            packed.write(root / name, name)
    return archive


def test_mcpbignore_keeps_files_the_release_check_rejects_out() -> None:
    packed = _packed_files(REPO_ROOT)
    for name in ("CHANGELOG.md", "SECURITY.md", "server.json", ".mcpbignore"):
        assert (REPO_ROOT / name).exists()
        assert name not in packed
    assert not [name for name in packed if name.startswith(("tests/", "docs/", "scripts/"))]
    assert "src/openadapt_agent/mcpb_entry.py" in packed
    assert "skills/openadapt-gui-write/SKILL.md" in packed


def test_real_tree_packs_into_a_bundle_the_release_check_accepts(tmp_path: Path) -> None:
    archive = _zip(REPO_ROOT, _packed_files(REPO_ROOT), tmp_path / "openadapt-agent.mcpb")
    _load_checker().check(archive)


def test_packed_files_match_the_real_packer(tmp_path: Path) -> None:
    """Cross-check the offline file list against the pinned packer, if it is cached."""
    match = re.search(r"@anthropic-ai/mcpb@([0-9.]+) pack", RELEASE_WORKFLOW.read_text())
    assert match, "release.yml no longer packs with a pinned @anthropic-ai/mcpb"
    if match.group(1) != "2.1.2":
        pytest.fail("update MCPB_DEFAULT_EXCLUDES from the new mcpb release, then the pin here")
    npx = shutil.which("npx")
    if npx is None:
        pytest.skip("npx is not installed")
    package = f"@anthropic-ai/mcpb@{match.group(1)}"
    # Offline and no install: run the packer only if it is already cached.
    env = {**os.environ, "npm_config_offline": "true"}
    probe = subprocess.run(
        [npx, "--offline", "--no-install", package, "--version"],
        env=env, capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip
    if probe.returncode != 0:
        pytest.skip(f"{package} is not in the npx cache")
    archive = tmp_path / "openadapt-agent.mcpb"
    result = subprocess.run(
        [npx, "--offline", "--no-install", package, "pack", str(REPO_ROOT), str(archive)],
        env=env, capture_output=True, text=True, timeout=120, check=False,
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(archive) as packed:
        real = sorted(item.filename for item in packed.infolist() if not item.is_dir())
    assert real == _packed_files(REPO_ROOT)
    _load_checker().check(archive)
