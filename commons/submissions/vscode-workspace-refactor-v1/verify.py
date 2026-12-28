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


def _func_defs_by_name(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
    }


def _assign_dump_by_target(tree: ast.Module) -> dict[str, str]:
    assigns: dict[str, str] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            assigns[node.targets[0].id] = ast.dump(node.value)
    return assigns


def _collect_symbol_mentions(tree: ast.Module, symbol: str) -> int:
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == symbol:
            count += 1
        elif isinstance(node, ast.FunctionDef) and node.name == symbol:
            count += 1
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == symbol or alias.asname == symbol:
                    count += 1
    return count


def _count_direct_calls(tree: ast.Module, symbol: str) -> int:
    return sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == symbol
    )


def _imports_from_helpers(tree: ast.Module) -> set[str]:
    imported: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "helpers":
            for alias in node.names:
                imported.add(alias.name)
    return imported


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
    expected_calls = int(goal.get("expected_app_call_count", 2))

    before_helpers_ast = _parse_module(before.get("helpers_src"))
    before_app_ast = _parse_module(before.get("app_src"))
    if before_helpers_ast is None or before_app_ast is None:
        return "reconciliation_required", None

    # Platform guard: s_0 must not already satisfy the goal state.
    if (
        before_settings.get("editor.formatOnSave") is True
        and type(before_settings.get("editor.tabSize")) is int
        and before_settings.get("editor.tabSize") == int(goal_settings["editor.tabSize"])
        and new_symbol in _func_defs_by_name(before_helpers_ast)
        and old_symbol not in _func_defs_by_name(before_helpers_ast)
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

    # helpers.py AST checks: target function renamed, signature/body preserved, siblings untouched.
    before_h_funcs = _func_defs_by_name(before_helpers_ast)
    after_h_funcs = _func_defs_by_name(after_helpers_ast)
    if old_symbol not in before_h_funcs:
        return "reconciliation_required", None
    if new_symbol not in after_h_funcs or old_symbol in after_h_funcs:
        return "wrong_effect", 0.0
    if _collect_symbol_mentions(after_helpers_ast, old_symbol) != 0:
        return "wrong_effect", 0.0

    # Compare target function signature & body modulo the renamed identifier.
    before_target_fn = before_h_funcs[old_symbol]
    after_target_fn = after_h_funcs[new_symbol]
    if ast.dump(before_target_fn.args) != ast.dump(after_target_fn.args):
        return "wrong_effect", 0.0
    if [ast.dump(s) for s in before_target_fn.body] != [
        ast.dump(s) for s in after_target_fn.body
    ]:
        return "wrong_effect", 0.0

    # Sibling functions and constants in helpers.py must remain identical.
    if _assign_dump_by_target(after_helpers_ast) != _assign_dump_by_target(
        before_helpers_ast
    ):
        return "wrong_effect", 0.0
    for fn_name, fn_node in before_h_funcs.items():
        if fn_name == old_symbol:
            continue
        if fn_name not in after_h_funcs or ast.dump(after_h_funcs[fn_name]) != ast.dump(
            fn_node
        ):
            return "wrong_effect", 0.0
    if set(after_h_funcs.keys()) != (set(before_h_funcs.keys()) - {old_symbol}) | {
        new_symbol
    }:
        return "wrong_effect", 0.0

    # app.py AST checks: import updated, zero stale references, exact call count, siblings untouched.
    after_imports = _imports_from_helpers(after_app_ast)
    if new_symbol not in after_imports or old_symbol in after_imports:
        return "wrong_effect", 0.0
    if _collect_symbol_mentions(after_app_ast, old_symbol) != 0:
        return "wrong_effect", 0.0
    if _count_direct_calls(after_app_ast, new_symbol) != expected_calls:
        return "wrong_effect", 0.0
    if _assign_dump_by_target(after_app_ast) != _assign_dump_by_target(before_app_ast):
        return "wrong_effect", 0.0

    before_app_funcs = _func_defs_by_name(before_app_ast)
    after_app_funcs = _func_defs_by_name(after_app_ast)
    if "get_workspace_tag" not in after_app_funcs or ast.dump(
        after_app_funcs["get_workspace_tag"]
    ) != ast.dump(before_app_funcs["get_workspace_tag"]):
        return "wrong_effect", 0.0

    # Runtime execution probe must succeed and match pre-refactor outputs identically.
    before_probe = before.get("runtime_probe")
    after_probe = after.get("runtime_probe")
    if before_probe is None or after_probe is None or after_probe != before_probe:
        return "wrong_effect", 0.0

    return "verified", 1.0


VERIFIERS = {"exact_vscode_workspace_refactor": exact_vscode_workspace_refactor}
