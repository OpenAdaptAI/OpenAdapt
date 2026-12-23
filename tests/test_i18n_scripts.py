"""Tests for scripts/i18n/check_locales.py and scripts/i18n/sync_assets.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_I18N_DIR = REPO_ROOT / "scripts" / "i18n"
if str(SCRIPTS_I18N_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_I18N_DIR))

import check_locales  # noqa: E402
import sync_assets  # noqa: E402


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# check_locales.py tests
# ---------------------------------------------------------------------------


def test_repo_locales_pass_validation() -> None:
    errors = check_locales.validate_locales(REPO_ROOT / "locales")
    assert errors == [], f"Unexpected locale validation errors: {errors}"


def test_check_locales_detects_missing_and_extra_keys(tmp_path: Path) -> None:
    _write_json(tmp_path / "en" / "common.json", {"a": "Hello", "b": "World"})
    _write_json(tmp_path / "zh-CN" / "common.json", {"a": "你好", "c": "多余"})

    errors = check_locales.validate_locales(tmp_path)
    assert any("missing key 'b'" in e for e in errors)
    assert any("extra key 'c'" in e for e in errors)


def test_check_locales_detects_empty_values(tmp_path: Path) -> None:
    _write_json(tmp_path / "en" / "common.json", {"a": "Hello"})
    _write_json(tmp_path / "zh-CN" / "common.json", {"a": "   "})

    errors = check_locales.validate_locales(tmp_path)
    assert any("empty value" in e for e in errors)


def test_check_locales_rejects_nested_json(tmp_path: Path) -> None:
    _write_json(tmp_path / "en" / "common.json", {"nested": {"k": "v"}})
    _write_json(tmp_path / "zh-CN" / "common.json", {"nested": {"k": "值"}})

    errors = check_locales.validate_locales(tmp_path)
    assert any("flat JSON only" in e for e in errors)


def test_check_locales_detects_placeholder_mismatch(tmp_path: Path) -> None:
    _write_json(tmp_path / "en" / "notifications.json", {"body": "{count} items by {user}"})
    _write_json(tmp_path / "zh-CN" / "notifications.json", {"body": "{n} 项，来自 {user}"})

    errors = check_locales.validate_locales(tmp_path)
    assert any("placeholder mismatch" in e for e in errors)


def test_check_locales_detects_missing_namespace(tmp_path: Path) -> None:
    _write_json(tmp_path / "en" / "common.json", {"ok": "OK"})
    _write_json(tmp_path / "en" / "portal.json", {"title": "Portal"})
    _write_json(tmp_path / "zh-CN" / "common.json", {"ok": "确定"})

    errors = check_locales.validate_locales(tmp_path)
    assert any("missing namespace file 'portal.json'" in e for e in errors)


def test_check_locales_enforces_no_change_claims_on_coarse_halt(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "en" / "common.json",
        {
            "outcome.HALTED.label": "Stopped safely, nothing was written",
            "outcome.HALTED_BEFORE_EFFECT.label": "Stopped before saving. Nothing was written.",
        },
    )
    _write_json(
        tmp_path / "zh-CN" / "common.json",
        {
            "outcome.HALTED.label": "已暂停，未写入任何内容",
            "outcome.HALTED_BEFORE_EFFECT.label": "保存前已中止，未写入任何内容。",
        },
    )

    errors = check_locales.validate_locales(tmp_path)
    # Coarse HALTED must fail in both en and zh-CN
    assert any("outcome.HALTED.label" in e and "en/common.json" in e for e in errors)
    assert any("outcome.HALTED.label" in e and "zh-CN/common.json" in e for e in errors)
    # HALTED_BEFORE_EFFECT proves no effect, so it must be allowed
    assert not any("HALTED_BEFORE_EFFECT" in e for e in errors)


def test_check_locales_cli_exit_codes(tmp_path: Path) -> None:
    _write_json(tmp_path / "en" / "common.json", {"k": "Value {x}"})
    _write_json(tmp_path / "zh-CN" / "common.json", {"k": "值 {x}"})
    assert check_locales.main(["--locales-dir", str(tmp_path)]) == 0

    _write_json(tmp_path / "zh-CN" / "common.json", {"k": "值 {y}"})
    assert check_locales.main(["--locales-dir", str(tmp_path)]) == 1


# ---------------------------------------------------------------------------
# sync_assets.py tests
# ---------------------------------------------------------------------------


def test_sync_assets_copies_and_checks_cleanly(tmp_path: Path) -> None:
    _write_json(tmp_path / "locales" / "glossary.zh-CN.json", {"schema_version": "v1"})
    _write_json(tmp_path / "locales" / "en" / "common.json", {"hello": "Hello"})
    _write_json(tmp_path / "locales" / "zh-CN" / "common.json", {"hello": "你好"})

    # Before sync, --check must fail.
    assert sync_assets.main(["--root", str(tmp_path), "--check"]) == 1

    # Sync copies into all target dirs (and does not copy top-level glossary).
    assert sync_assets.main(["--root", str(tmp_path)]) == 0
    for rel_target in sync_assets.TARGET_RELATIVE_DIRS:
        target = tmp_path / rel_target
        assert (target / "en" / "common.json").read_text(encoding="utf-8") == (
            tmp_path / "locales" / "en" / "common.json"
        ).read_text(encoding="utf-8")
        assert (target / "zh-CN" / "common.json").read_text(encoding="utf-8") == (
            tmp_path / "locales" / "zh-CN" / "common.json"
        ).read_text(encoding="utf-8")
        assert not (target / "glossary.zh-CN.json").exists()

    # After sync, --check must pass.
    assert sync_assets.main(["--root", str(tmp_path), "--check"]) == 0


def test_sync_assets_detects_drift_and_cleans_stale_files(tmp_path: Path) -> None:
    _write_json(tmp_path / "locales" / "en" / "common.json", {"hello": "Hello"})
    _write_json(tmp_path / "locales" / "zh-CN" / "common.json", {"hello": "你好"})
    assert sync_assets.main(["--root", str(tmp_path)]) == 0

    first_target = tmp_path / sync_assets.TARGET_RELATIVE_DIRS[0]
    # Mutate one target file -> --check fails.
    _write_json(first_target / "en" / "common.json", {"hello": "Tampered"})
    assert sync_assets.main(["--root", str(tmp_path), "--check"]) == 1

    # Add a stale file -> re-sync removes it and restores parity.
    stale = first_target / "en" / "stale.json"
    _write_json(stale, {"old": "val"})
    assert sync_assets.main(["--root", str(tmp_path)]) == 0
    assert not stale.exists()
    assert sync_assets.main(["--root", str(tmp_path), "--check"]) == 0
