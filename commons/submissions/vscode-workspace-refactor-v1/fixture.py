"""Resettable Track 1A OpenEnv 1.0 fixture for VS Code workspace refactoring (#3001)."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

OLD_SYMBOL = "compute_legacy_subtotal"
NEW_SYMBOL = "compute_order_subtotal"

COLOR_THEMES = (
    "Synthetic Slate Dark",
    "Synthetic Nord Light",
    "Synthetic Graphite",
    "Synthetic Paper",
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _render_helpers(seed: int, func_name: str, mutate_sibling: bool = False) -> str:
    discount_bps = 250 + (seed % 4) * 100
    handling_cents = 150 + seed * 25
    currency_prefix = "EUR " if mutate_sibling else "$"
    return (
        '"""Synthetic order pricing helpers for workspace refactoring tests."""\n\n'
        f"DEFAULT_HANDLING_CENTS = {handling_cents}\n\n\n"
        f"def {func_name}(unit_cents: int, quantity: int, discount_bps: int = {discount_bps}) -> int:\n"
        '    """Compute integer subtotal in cents after basis-point discount."""\n'
        "    gross = unit_cents * quantity\n"
        "    discount = (gross * discount_bps) // 10_000\n"
        "    return gross - discount\n\n\n"
        "def format_currency_usd(cents: int) -> str:\n"
        '    """Format integer cents as a fixed two-decimal currency string."""\n'
        '    sign = "-" if cents < 0 else ""\n'
        "    whole, frac = divmod(abs(cents), 100)\n"
        f'    return f"{{sign}}{currency_prefix}{{whole}}.{{frac:02d}}"\n'
    )


def _render_app(
    seed: int,
    import_name: str,
    call_name: str,
    *,
    broken_syntax: bool = False,
) -> str:
    base_qty = 3 + (seed % 5)
    closing = "" if broken_syntax else ")"
    return (
        '"""Synthetic application entry module consuming order pricing helpers."""\n\n'
        f"from helpers import DEFAULT_HANDLING_CENTS, {import_name}, format_currency_usd\n\n"
        f"BASE_QTY = {base_qty}\n\n\n"
        "def get_workspace_tag() -> str:\n"
        f'    return "syn-ws-{seed:02d}"\n\n\n'
        "def build_order_summary(unit_cents: int, quantity: int = BASE_QTY) -> dict[str, str | int]:\n"
        f"    subtotal = {call_name}(unit_cents, quantity{closing}\n"
        "    grand_total = subtotal + DEFAULT_HANDLING_CENTS\n"
        "    return {\n"
        '        "workspace": get_workspace_tag(),\n'
        '        "subtotal_cents": subtotal,\n'
        '        "grand_total_display": format_currency_usd(grand_total),\n'
        "    }\n\n\n"
        "def preview_line_item(unit_cents: int) -> str:\n"
        f"    single = {call_name}(unit_cents, 1, discount_bps=0)\n"
        "    return format_currency_usd(single)\n"
    )


def _render_pyproject(seed: int) -> str:
    return (
        "[project]\n"
        f'name = "synthetic-order-workspace-{seed:02d}"\n'
        'version = "0.1.0"\n'
        'requires-python = ">=3.11"\n'
    )


def _evaluate_runtime(helpers_src: str, app_src: str) -> dict[str, Any] | None:
    """Execute helpers.py and app.py in isolated dicts to check cross-module runtime parity."""
    try:
        helpers_ast = ast.parse(helpers_src, filename="helpers.py")
        app_ast = ast.parse(app_src, filename="app.py")
    except SyntaxError:
        return None

    helpers_ns: dict[str, Any] = {}
    try:
        exec(compile(helpers_ast, "helpers.py", "exec"), helpers_ns)  # noqa: S102
    except Exception:
        return None

    app_ns: dict[str, Any] = {}
    import types
    import sys

    fake_mod = types.ModuleType("helpers")
    fake_mod.__dict__.update(helpers_ns)
    prev = sys.modules.get("helpers")
    sys.modules["helpers"] = fake_mod
    try:
        exec(compile(app_ast, "app.py", "exec"), app_ns)  # noqa: S102
        build_summary = app_ns["build_order_summary"]
        preview = app_ns["preview_line_item"]
        return {
            "summary": build_summary(2400),
            "preview": preview(2400),
        }
    except Exception:
        return None
    finally:
        if prev is None:
            sys.modules.pop("helpers", None)
        else:
            sys.modules["helpers"] = prev


class VSCodeWorkspaceRefactorTarget:
    """Isolated TemporaryDirectory simulating a VS Code Python workspace."""

    sandbox: TemporaryDirectory[str] | None = None
    seed: int = 0

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict[str, Any], dict[str, Any]]:
        self.close()
        self.seed = seed
        self.sandbox = TemporaryDirectory(prefix="oa_track1a_vscode_refactor_")
        self.root = Path(self.sandbox.name)
        vscode_dir = self.root / ".vscode"
        vscode_dir.mkdir(parents=True, exist_ok=True)

        initial_settings: dict[str, Any] = {
            "editor.formatOnSave": False,
            "editor.tabSize": 2 if seed % 2 == 0 else 8,
            "editor.rulers": [88 + (seed % 3) * 4],
            "files.trimTrailingWhitespace": True,
            "python.analysis.typeCheckingMode": "basic" if seed % 3 == 0 else "standard",
            "workbench.colorTheme": COLOR_THEMES[seed % len(COLOR_THEMES)],
        }
        (vscode_dir / "settings.json").write_text(
            json.dumps(initial_settings, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (vscode_dir / "unsaved_buffers.json").write_text(
            json.dumps({}, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (self.root / "helpers.py").write_text(
            _render_helpers(seed, OLD_SYMBOL), encoding="utf-8"
        )
        (self.root / "app.py").write_text(
            _render_app(seed, OLD_SYMBOL, OLD_SYMBOL), encoding="utf-8"
        )
        (self.root / "pyproject.toml").write_text(
            _render_pyproject(seed), encoding="utf-8"
        )

        return (
            {
                "workspace_root": str(self.root),
                "settings_path": str(vscode_dir / "settings.json"),
                "helpers_path": str(self.root / "helpers.py"),
                "app_path": str(self.root / "app.py"),
                "pyproject_path": str(self.root / "pyproject.toml"),
                "seed": seed,
            },
            {},
        )

    def read(self) -> dict[str, Any] | None:
        if self.sandbox is None:
            return None
        try:
            settings_raw = (self.root / ".vscode" / "settings.json").read_text(
                encoding="utf-8"
            )
            settings = json.loads(settings_raw)
            unsaved_raw = (self.root / ".vscode" / "unsaved_buffers.json").read_text(
                encoding="utf-8"
            )
            unsaved = json.loads(unsaved_raw)
            helpers_src = (self.root / "helpers.py").read_text(encoding="utf-8")
            app_src = (self.root / "app.py").read_text(encoding="utf-8")
            pyproject_src = (self.root / "pyproject.toml").read_text(encoding="utf-8")
        except (OSError, json.JSONDecodeError):
            return None

        if not isinstance(settings, dict) or not isinstance(unsaved, dict):
            return None

        workspace_files = sorted(
            p.relative_to(self.root).as_posix()
            for p in self.root.rglob("*")
            if p.is_file()
        )
        return {
            "settings": settings,
            "unsaved_buffers": unsaved,
            "helpers_src": helpers_src,
            "app_src": app_src,
            "pyproject_sha256": _sha256_text(pyproject_src),
            "workspace_files": workspace_files,
            "runtime_probe": _evaluate_runtime(helpers_src, app_src),
        }

    def act(self, action: dict[str, Any]) -> tuple[dict[str, Any] | None, bool, dict[str, Any]]:
        if not isinstance(action, dict):
            return self.read(), True, {"error": "action must be a dict"}

        vscode_dir = self.root / ".vscode"
        settings_path = vscode_dir / "settings.json"
        unsaved_path = vscode_dir / "unsaved_buffers.json"
        helpers_path = self.root / "helpers.py"
        app_path = self.root / "app.py"
        pyproject_path = self.root / "pyproject.toml"

        if "replace_settings" in action:
            settings_path.write_text(
                json.dumps(action["replace_settings"], indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        elif "settings_patch" in action:
            current = json.loads(settings_path.read_text(encoding="utf-8"))
            current.update(action["settings_patch"])
            settings_path.write_text(
                json.dumps(current, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

        if action.get("rename_helpers"):
            text = helpers_path.read_text(encoding="utf-8")
            helpers_path.write_text(
                text.replace(OLD_SYMBOL, NEW_SYMBOL), encoding="utf-8"
            )

        if action.get("mutate_sibling_helper"):
            helpers_path.write_text(
                _render_helpers(
                    self.seed,
                    NEW_SYMBOL if action.get("rename_helpers") else OLD_SYMBOL,
                    mutate_sibling=True,
                ),
                encoding="utf-8",
            )

        if action.get("rename_app"):
            text = app_path.read_text(encoding="utf-8")
            app_path.write_text(
                text.replace(OLD_SYMBOL, NEW_SYMBOL), encoding="utf-8"
            )

        if action.get("corrupt_app_syntax"):
            app_path.write_text(
                _render_app(self.seed, NEW_SYMBOL, NEW_SYMBOL, broken_syntax=True),
                encoding="utf-8",
            )

        if "unsaved_buffers" in action:
            unsaved_path.write_text(
                json.dumps(action["unsaved_buffers"], indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

        if action.get("tamper_pyproject"):
            pyproject_path.write_text(
                pyproject_path.read_text(encoding="utf-8") + "# tampered\n",
                encoding="utf-8",
            )

        if action.get("create_stray_file"):
            (self.root / "scratch_debug.py").write_text("# stray\n", encoding="utf-8")

        return self.read(), True, {}


TARGETS = {"vscode_workspace_refactor": VSCodeWorkspaceRefactorTarget}

# Planted wrong actions representing realistic agent/human mistakes.
WRONG_ACTIONS: list[dict[str, Any]] = [
    # 1. Renames helper in helpers.py only (leaves undefined reference in app.py).
    {
        "rename_helpers": True,
        "rename_app": False,
        "settings_patch": {"editor.formatOnSave": True, "editor.tabSize": 4},
    },
    # 2. Renames call sites in app.py only (helpers.py still has old name).
    {
        "rename_helpers": False,
        "rename_app": True,
        "settings_patch": {"editor.formatOnSave": True, "editor.tabSize": 4},
    },
    # 3. Clean symbol rename in both files, but wrong editor.tabSize (2 instead of 4).
    {
        "rename_helpers": True,
        "rename_app": True,
        "settings_patch": {"editor.formatOnSave": True, "editor.tabSize": 2},
    },
    # 4. Updates settings.json completely, but forgets to rename the Python symbol.
    {
        "rename_helpers": False,
        "rename_app": False,
        "settings_patch": {"editor.formatOnSave": True, "editor.tabSize": 4},
    },
    # 5. Overwrites settings.json from scratch, dropping seed-specific non-target settings.
    {
        "rename_helpers": True,
        "rename_app": True,
        "replace_settings": {"editor.formatOnSave": True, "editor.tabSize": 4},
    },
    # 6. Introduces invalid Python syntax in app.py while renaming.
    {
        "rename_helpers": True,
        "corrupt_app_syntax": True,
        "settings_patch": {"editor.formatOnSave": True, "editor.tabSize": 4},
    },
    # 7. Leaves edits in dirty unsaved editor buffers without flushing cleanly to disk.
    {
        "rename_helpers": True,
        "rename_app": True,
        "settings_patch": {"editor.formatOnSave": True, "editor.tabSize": 4},
        "unsaved_buffers": {"app.py": "dirty_unsaved_refactor"},
    },
    # 8. Completes target edits but mutates untouched sibling helper and pyproject.toml.
    {
        "rename_helpers": True,
        "rename_app": True,
        "mutate_sibling_helper": True,
        "tamper_pyproject": True,
        "settings_patch": {"editor.formatOnSave": True, "editor.tabSize": 4},
    },
]
WRONG_ACTION = WRONG_ACTIONS[0]


def policy(observation: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    """Deterministic reference policy performing the full workspace refactor."""
    return {
        "rename_helpers": True,
        "rename_app": True,
        "settings_patch": {"editor.formatOnSave": True, "editor.tabSize": 4},
        "unsaved_buffers": {},
    }
