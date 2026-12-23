#!/usr/bin/env python3
"""CI validator for OpenAdapt canonical locale catalogs under ``locales/``.

Checks enforced:
1. Valid JSON and flat ``dict[str, str]`` structure for every ``locales/<locale>/*.json``.
2. 100% namespace file parity between ``en`` and every other locale (e.g. ``zh-CN``).
3. 100% key parity between ``en/<ns>.json`` and ``<locale>/<ns>.json``.
4. Non-empty values for every key in every locale.
5. 100% ``{var}`` placeholder parity between ``en`` and every other locale.
6. ``no_change_claims`` safety rule: coarse halt/fail strings (keys without
   proof-of-no-effect qualifiers) must never claim "nothing was written" /
   "未写入" / "无更改" / "安全停止".
7. ``glossary.zh-CN.json`` structural and ``no_change_claims`` validation (when present).

Usage:
    python scripts/i18n/check_locales.py
    python scripts/i18n/check_locales.py --locales-dir /path/to/locales
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

DEFAULT_LOCALES_DIR = Path(__file__).resolve().parents[2] / "locales"
REFERENCE_LOCALE = "en"

PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")

# Aligned with packages/types/openadapt_types/vocabulary/vocabulary.json `no_change_claims`.
EN_NO_CHANGE_CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\bnothing\s+(was\s+|were\s+|has\s+been\s+|got\s+)?(written|changed|saved|entered|submitted|modified)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(did\s+not|didn't|was\s+not|wasn't|has\s+not|hasn't|never)\s+(change|changed|write|written|save|saved)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bno\s+(changes?|writes?)\s+(was\s+|were\s+)?(made|written)\b", re.IGNORECASE),
    re.compile(r"\bhalted\s+before\s+writing\b", re.IGNORECASE),
    re.compile(r"\bstopped\s+safely\b", re.IGNORECASE),
    re.compile(r"\bsafe\s+to\s+(re-?run|retry|try\s+again|run\s+(it\s+|this\s+)?again)\b", re.IGNORECASE),
    re.compile(r"\b(record|chart|entry)\s+(is|was|stays|stayed|remains|remained)\s+unchanged\b", re.IGNORECASE),
)

ZH_NO_CHANGE_CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"未写入"),
    re.compile(r"没有写入"),
    re.compile(r"未更改"),
    re.compile(r"没有任何更改"),
    re.compile(r"无更改"),
    re.compile(r"未保存任何"),
    re.compile(r"没有保存任何"),
    re.compile(r"安全停止"),
    re.compile(r"可安全重试"),
    re.compile(r"不会重复写入"),
)

# Keys that indicate a coarse halt/fail outcome where no-change claims are prohibited.
COARSE_HALT_KEY_RE = re.compile(
    r"(^|[._])(halted|failed|coarse_halt)([._]|$)",
    re.IGNORECASE,
)

# Qualifiers that explicitly prove no effect occurred (matching vocabulary.json proof_tokens).
PROOF_KEY_QUALIFIER_RE = re.compile(
    r"(before_effect|before_change|before_saving|rejected_policy|canceled|failed_platform|not_saved|reject|refused)",
    re.IGNORECASE,
)


def extract_placeholders(text: str) -> set[str]:
    """Return the set of ``{var}`` placeholder names in ``text``."""
    return set(PLACEHOLDER_RE.findall(text))


def is_coarse_halt_key(key: str) -> bool:
    """Return True if ``key`` names a coarse halt/fail surface where no-change claims are forbidden."""
    return bool(COARSE_HALT_KEY_RE.search(key)) and not bool(PROOF_KEY_QUALIFIER_RE.search(key))


def find_no_change_claim_violation(text: str, *, locale: str) -> str | None:
    """Return the matched forbidden pattern string if ``text`` violates ``no_change_claims``."""
    patterns = ZH_NO_CHANGE_CLAIM_PATTERNS if locale.startswith("zh") else EN_NO_CHANGE_CLAIM_PATTERNS
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            return match.group(0)
    return None


def _load_flat_catalog(path: Path) -> tuple[dict[str, str] | None, list[str]]:
    errors: list[str] = []
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, [f"{path}: invalid JSON ({exc})"]

    if not isinstance(raw, dict):
        return None, [f"{path}: root must be a flat JSON object"]

    catalog: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            errors.append(f"{path}: invalid empty or non-string key {key!r}")
            continue
        if not isinstance(value, str):
            errors.append(
                f"{path}: key {key!r} must map to a string (flat JSON only), got {type(value).__name__}"
            )
            continue
        if not value.strip():
            errors.append(f"{path}: key {key!r} has an empty value")
            continue
        catalog[key] = value
    return catalog, errors


def _validate_glossary(glossary_path: Path) -> list[str]:
    errors: list[str] = []
    try:
        data: Any = json.loads(glossary_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{glossary_path}: invalid JSON ({exc})"]

    if not isinstance(data, dict):
        return [f"{glossary_path}: root must be a JSON object"]

    for field in ("schema_version", "locale", "do_not_translate", "terms", "outcomes"):
        if field not in data:
            errors.append(f"{glossary_path}: missing required field {field!r}")

    outcomes = data.get("outcomes")
    if isinstance(outcomes, dict):
        for code, entry in outcomes.items():
            if not isinstance(entry, dict):
                errors.append(f"{glossary_path}: outcome {code!r} must be an object")
                continue
            if entry.get("no_change_claim_allowed") is False:
                for label_field in ("zh_business", "zh_detail"):
                    val = entry.get(label_field)
                    if isinstance(val, str):
                        hit = find_no_change_claim_violation(val, locale="zh-CN")
                        if hit:
                            errors.append(
                                f"{glossary_path}: outcome {code!r}.{label_field} violates "
                                f"no_change_claims ({hit!r})"
                            )
    return errors


def validate_locales(locales_dir: Path) -> list[str]:
    """Validate all locale catalogs under ``locales_dir``.

    Returns a list of error strings (empty if all checks pass).
    """
    errors: list[str] = []
    if not locales_dir.is_dir():
        return [f"Locales directory not found: {locales_dir}"]

    glossary_path = locales_dir / "glossary.zh-CN.json"
    if glossary_path.is_file():
        errors.extend(_validate_glossary(glossary_path))

    locale_dirs = sorted(p for p in locales_dir.iterdir() if p.is_dir())
    locale_names = [p.name for p in locale_dirs]
    if REFERENCE_LOCALE not in locale_names:
        return errors + [f"Reference locale directory '{REFERENCE_LOCALE}' not found in {locales_dir}"]

    ref_dir = locales_dir / REFERENCE_LOCALE
    ref_files = {p.name: p for p in sorted(ref_dir.glob("*.json")) if p.is_file()}
    if not ref_files:
        return errors + [f"No namespace JSON files found in {ref_dir}"]

    # Load and validate reference locale catalogs first.
    ref_catalogs: dict[str, dict[str, str]] = {}
    for ns_name, ref_path in ref_files.items():
        catalog, cat_errors = _load_flat_catalog(ref_path)
        errors.extend(cat_errors)
        if catalog is not None:
            ref_catalogs[ns_name] = catalog
            for key, value in catalog.items():
                if is_coarse_halt_key(key):
                    hit = find_no_change_claim_violation(value, locale=REFERENCE_LOCALE)
                    if hit:
                        errors.append(
                            f"{ref_path}: key {key!r} violates no_change_claims ({hit!r})"
                        )

    # Validate every non-reference locale against the reference locale.
    for locale_dir in locale_dirs:
        locale = locale_dir.name
        if locale == REFERENCE_LOCALE:
            continue

        target_files = {p.name: p for p in sorted(locale_dir.glob("*.json")) if p.is_file()}
        missing_ns = sorted(set(ref_files) - set(target_files))
        extra_ns = sorted(set(target_files) - set(ref_files))
        for ns in missing_ns:
            errors.append(f"{locale_dir}: missing namespace file {ns!r}")
        for ns in extra_ns:
            errors.append(f"{locale_dir}: unexpected extra namespace file {ns!r}")

        for ns_name in sorted(set(ref_files) & set(target_files)):
            target_path = target_files[ns_name]
            target_catalog, cat_errors = _load_flat_catalog(target_path)
            errors.extend(cat_errors)
            if target_catalog is None or ns_name not in ref_catalogs:
                continue

            ref_catalog = ref_catalogs[ns_name]
            ref_keys = set(ref_catalog)
            target_keys = set(target_catalog)

            for key in sorted(ref_keys - target_keys):
                errors.append(f"{target_path}: missing key {key!r}")
            for key in sorted(target_keys - ref_keys):
                errors.append(f"{target_path}: extra key {key!r} not in {REFERENCE_LOCALE}/{ns_name}")

            for key in sorted(ref_keys & target_keys):
                ref_ph = extract_placeholders(ref_catalog[key])
                target_ph = extract_placeholders(target_catalog[key])
                if ref_ph != target_ph:
                    errors.append(
                        f"{target_path}: placeholder mismatch for {key!r}: "
                        f"expected {sorted(ref_ph)}, got {sorted(target_ph)}"
                    )
                if is_coarse_halt_key(key):
                    hit = find_no_change_claim_violation(target_catalog[key], locale=locale)
                    if hit:
                        errors.append(
                            f"{target_path}: key {key!r} violates no_change_claims ({hit!r})"
                        )

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate canonical OpenAdapt locale JSON files."
    )
    parser.add_argument(
        "--locales-dir",
        type=Path,
        default=DEFAULT_LOCALES_DIR,
        help="Path to the canonical locales/ directory.",
    )
    args = parser.parse_args(argv)

    errors = validate_locales(args.locales_dir.resolve())
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print(f"OK: locale validation passed for {args.locales_dir.resolve()}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
