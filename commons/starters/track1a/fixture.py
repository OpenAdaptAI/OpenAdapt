"""Minimal resettable Track 1A OpenEnv 1.0 starter fixture (synthetic VS Code settings)."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory


class VSCodeSettingsTarget:
    """Isolated TemporaryDirectory workspace holding .vscode/settings.json."""

    sandbox: TemporaryDirectory[str] | None = None

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict, dict]:
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_track1a_starter_")
        self.root = Path(self.sandbox.name)
        vscode_dir = self.root / ".vscode"
        vscode_dir.mkdir()
        initial = {
            "editor.formatOnSave": False,
            "editor.tabSize": 2 if seed % 2 == 0 else 8,
        }
        (vscode_dir / "settings.json").write_text(
            json.dumps(initial, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return {"settings_path": str(vscode_dir / "settings.json"), "seed": seed}, {}

    def read(self) -> dict | None:
        try:
            raw = (self.root / ".vscode" / "settings.json").read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def act(self, action: dict) -> tuple[dict | None, bool, dict]:
        settings_path = self.root / ".vscode" / "settings.json"
        current = self.read() or {}
        current.update(action)
        settings_path.write_text(
            json.dumps(current, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return self.read(), True, {}


TARGETS = {"vscode_settings": VSCodeSettingsTarget}

# Used by scripts/commons_ci_gate.py to verify verify.py rejects a planted wrong state.
WRONG_ACTION = {"editor.formatOnSave": True, "editor.tabSize": 2}


def policy(observation: dict, info: dict) -> dict:
    """Deterministic reference policy for reset verification."""
    return {"editor.formatOnSave": True, "editor.tabSize": 4}
