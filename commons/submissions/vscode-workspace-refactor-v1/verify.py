"""Deterministic Track 1A verifier for VS Code workspace refactoring (#3001)."""

from __future__ import annotations

import ast
from typing import Any


def _parse_module(source: Any) -> ast.Module | None:
    if not isinstance(source, str):
        return None
    try:
        return ast.parse(source)
    except SyntaxError:
        return None


class _RenameSymbol(ast.NodeTransformer):
    """Rename one module-level function where it is defined, imported, and used."""

    def __init__(self, old: str, new: str) -> None:
        self.old, self.new = old, new

    def visit_Name(self, node: ast.Name) -> ast.Name:
        if node.id == self.old:
            node.id = self.new
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        if node.name == self.old:
            node.name = self.new
        self.generic_visit(node)
        return node

    def visit_alias(self, node: ast.alias) -> ast.alias:
        if node.name == self.old:
            node.name = self.new
        return node


def _defines(tree: ast.Module, symbol: str) -> bool:
    return any(isinstance(n, ast.FunctionDef) and n.name == symbol for n in tree.body)


def exact_vscode_workspace_refactor(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    goal: dict[str, Any],
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None

    if after == before:
        return "halted_before_effect", 0.0

    before_settings = before.get("settings")
    after_settings = after.get("settings")
    goal_settings = goal.get("settings")
    if (
        not isinstance(before_settings, dict)
        or not isinstance(after_settings, dict)
        or not isinstance(goal_settings, dict)
    ):
        return "reconciliation_required", None

    old_symbol = str(goal["old_symbol"])
    new_symbol = str(goal["new_symbol"])

    before_helpers_ast = _parse_module(before.get("helpers_src"))
    before_app_ast = _parse_module(before.get("app_src"))
    if before_helpers_ast is None or before_app_ast is None:
        return "reconciliation_required", None

    # Platform guard: s_0 must not already satisfy the goal state.
    if (
        before_settings.get("editor.formatOnSave") is True
        and type(before_settings.get("editor.tabSize")) is int
        and before_settings.get("editor.tabSize") == int(goal_settings["editor.tabSize"])
        and _defines(before_helpers_ast, new_symbol)
        and not _defines(before_helpers_ast, old_symbol)
    ):
        return "failed_platform", None

    # Dirty unsaved editor buffers must be flushed cleanly to disk.
    after_unsaved = after.get("unsaved_buffers")
    if not isinstance(after_unsaved, dict) or len(after_unsaved) != 0:
        return "wrong_effect", 0.0

    # Untouched workspace surface checks: exact file set and pyproject.toml hash.
    if after.get("workspace_files") != before.get("workspace_files"):
        return "wrong_effect", 0.0
    if after.get("pyproject_sha256") != before.get("pyproject_sha256"):
        return "wrong_effect", 0.0

    # Settings check: exact key set, exact target types/values, untouched non-target keys.
    if set(after_settings.keys()) != set(before_settings.keys()):
        return "wrong_effect", 0.0
    if after_settings.get("editor.formatOnSave") is not True:
        return "wrong_effect", 0.0
    tab_size = after_settings.get("editor.tabSize")
    if type(tab_size) is not int or tab_size != int(goal_settings["editor.tabSize"]):
        return "wrong_effect", 0.0
    for key, before_val in before_settings.items():
        if key in goal_settings:
            continue
        if after_settings.get(key) != before_val:
            return "wrong_effect", 0.0

    # Syntax validity check on both Python modules.
    after_helpers_ast = _parse_module(after.get("helpers_src"))
    after_app_ast = _parse_module(after.get("app_src"))
    if after_helpers_ast is None or after_app_ast is None:
        return "wrong_effect", 0.0

    if not _defines(before_helpers_ast, old_symbol):
        return "reconciliation_required", None

    # Each saved module must be the starting module with only this symbol renamed. Comparing
    # whole modules covers every statement, and never runs the edited code in the grader.
    for before_ast, after_ast in (
        (before_helpers_ast, after_helpers_ast),
        (before_app_ast, after_app_ast),
    ):
        expected = _RenameSymbol(old_symbol, new_symbol).visit(before_ast)
        if ast.dump(after_ast) != ast.dump(expected):
            return "wrong_effect", 0.0

    return "verified", 1.0


VERIFIERS = {"exact_vscode_workspace_refactor": exact_vscode_workspace_refactor}
