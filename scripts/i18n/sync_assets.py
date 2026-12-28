#!/usr/bin/env python3
"""Synchronize canonical locale JSON catalogs from ``locales/`` into package targets.

The repository root ``locales/<locale>/<namespace>.json`` directory is the single
source of truth.  Because sub-packages (Desktop React UI, Desktop Python backend,
and Desktop Tauri Rust shell) are built and packaged independently, this script
copies the canonical locale catalogs into each target package directory.

Usage:
    python scripts/i18n/sync_assets.py          # copy locales/ to all targets
    python scripts/i18n/sync_assets.py --check  # verify byte-for-byte parity
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[2]

TARGET_RELATIVE_DIRS: tuple[Path, ...] = (
    Path("packages/desktop/src/i18n/locales"),
    Path("packages/desktop/openadapt_desktop/locales"),
    Path("packages/desktop/src-tauri/locales"),
)


def collect_source_files(locales_dir: Path) -> dict[Path, Path]:
    """Return a mapping of relative ``<locale>/<ns>.json`` paths to absolute source files."""
    if not locales_dir.is_dir():
        raise FileNotFoundError(f"Canonical locales directory not found: {locales_dir}")

    files: dict[Path, Path] = {}
    for locale_dir in sorted(p for p in locales_dir.iterdir() if p.is_dir()):
        for json_file in sorted(locale_dir.glob("*.json")):
            if json_file.is_file():
                rel = json_file.relative_to(locales_dir)
                files[rel] = json_file
    return files


def _collect_target_files(target_dir: Path) -> set[Path]:
    if not target_dir.is_dir():
        return set()
    return {
        p.relative_to(target_dir)
        for p in target_dir.rglob("*.json")
        if p.is_file()
    }


def check_target(source_files: dict[Path, Path], target_dir: Path) -> list[str]:
    """Return a list of drift descriptions for a single target directory."""
    errors: list[str] = []
    if not target_dir.is_dir():
        return [f"Missing target directory: {target_dir}"]

    existing = _collect_target_files(target_dir)
    expected = set(source_files.keys())

    for rel in sorted(expected - existing):
        errors.append(f"Missing synced file: {target_dir / rel}")

    for rel in sorted(existing - expected):
        errors.append(f"Stale extra file in target: {target_dir / rel}")

    for rel in sorted(expected & existing):
        src_bytes = source_files[rel].read_bytes()
        dst_bytes = (target_dir / rel).read_bytes()
        if src_bytes != dst_bytes:
            errors.append(f"Out-of-sync file: {target_dir / rel}")

    return errors


def sync_target(source_files: dict[Path, Path], target_dir: Path) -> tuple[int, int]:
    """Sync canonical locale files into ``target_dir``.

    Returns ``(copied_count, removed_count)``.
    """
    target_dir.mkdir(parents=True, exist_ok=True)
    existing = _collect_target_files(target_dir)
    expected = set(source_files.keys())

    removed = 0
    for rel in sorted(existing - expected):
        stale = target_dir / rel
        stale.unlink()
        removed += 1
        # Remove empty parent locale directory if nothing remains.
        parent = stale.parent
        if parent != target_dir and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()

    copied = 0
    for rel, src_path in sorted(source_files.items()):
        dst_path = target_dir / rel
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        if not dst_path.exists() or dst_path.read_bytes() != src_path.read_bytes():
            shutil.copyfile(src_path, dst_path)
            copied += 1

    return copied, removed


def run_sync(root: Path, *, check: bool = False) -> list[str]:
    """Sync or check all target directories under ``root``.

    Returns a list of error messages (empty on success).
    """
    locales_dir = root / "locales"
    source_files = collect_source_files(locales_dir)
    if not source_files:
        return [f"No locale JSON files found under {locales_dir}"]

    errors: list[str] = []
    for rel_target in TARGET_RELATIVE_DIRS:
        target_dir = root / rel_target
        if check:
            errors.extend(check_target(source_files, target_dir))
        else:
            sync_target(source_files, target_dir)
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync canonical locales/ JSON files to package targets."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check that all target directories match locales/ without modifying files.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_ROOT,
        help="Repository root directory (defaults to OpenAdapt repo root).",
    )
    args = parser.parse_args(argv)

    try:
        errors = run_sync(args.root.resolve(), check=args.check)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        if args.check:
            print(
                "Run `python scripts/i18n/sync_assets.py` to synchronize locale assets.",
                file=sys.stderr,
            )
        return 1

    if args.check:
        print("OK: all synced locale assets match locales/.")
    else:
        print("OK: synchronized locales/ into all package targets.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
