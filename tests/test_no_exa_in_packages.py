"""Guardrail test: zero Exa imports or endpoints anywhere under ``packages/``.

Production execution packages (``openadapt-flow``, ``openadapt-types``,
``openadapt-capture``, ``openadapt-agent``, ``openadapt-verify``) must stay
strictly zero-egress for Exa. All Exa code belongs in offline/maintainer
tooling outside ``packages/``.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGES_DIR = REPO_ROOT / "packages"

FORBIDDEN_IMPORT_ROOTS = frozenset({"exa", "exa_py"})
FORBIDDEN_MODULE_PREFIXES = ("openadapt.drift", "openadapt.drift_cli")


def _iter_package_python_files() -> list[Path]:
    assert PACKAGES_DIR.is_dir(), f"Expected packages/ directory at {PACKAGES_DIR}"
    return sorted(PACKAGES_DIR.rglob("*.py"))


def test_no_exa_imports_in_packages() -> None:
    violations: list[str] = []
    for path in _iter_package_python_files():
        rel = path.relative_to(REPO_ROOT)
        source = path.read_text(encoding="utf-8", errors="ignore")
        if "api.exa.ai" in source:
            violations.append(f"{rel}: contains literal 'api.exa.ai'")
        try:
            tree = ast.parse(source, filename=str(rel))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root in FORBIDDEN_IMPORT_ROOTS or alias.name.startswith(
                        FORBIDDEN_MODULE_PREFIXES
                    ):
                        violations.append(f"{rel}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                root = mod.split(".")[0]
                if root in FORBIDDEN_IMPORT_ROOTS or mod.startswith(
                    FORBIDDEN_MODULE_PREFIXES
                ):
                    violations.append(f"{rel}:{node.lineno}: from {mod} import ...")
    assert not violations, "Forbidden Exa references under packages/:\n" + "\n".join(
        violations
    )
