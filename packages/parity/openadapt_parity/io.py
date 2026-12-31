"""Reading and writing JSON files, with errors that name the file and line."""

from __future__ import annotations

import codecs
import hashlib
import json
import math
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from decimal import MAX_EMAX, MIN_EMIN, Context, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"


class InputError(ValueError):
    """An input file does not match the documented format."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("; ".join(problems))


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON value")


def _exact_number(text: str) -> float | Decimal:
    """A float if it has the number's exact value, and otherwise a Decimal.

    A float keeps about 16 digits, so two large balances a cent apart can round
    to the same one.
    """
    number = float(text)
    if math.isinf(number):
        raise ValueError("a number is out of range")
    try:
        exact = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("a number is out of range") from exc
    if Decimal(repr(number)) == exact:
        return number
    # Drop trailing zeros, so that equal numbers have equal text.
    digits = len(exact.as_tuple().digits)
    return exact.normalize(Context(prec=digits, Emin=MIN_EMIN, Emax=MAX_EMAX))


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Refuse an object that repeats a key: the parser would keep only the last."""
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError(f"an object repeats the key {json.dumps(key)}")
        found[key] = value
    return found


def _parse(text: str) -> Any:
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_keys,
            parse_float=_exact_number,
            parse_constant=_refuse_constant,
        )
    except RecursionError as exc:
        raise ValueError("the values are nested too deeply") from exc


def dump_json(value: Any, **options: Any) -> str:
    """``json.dumps``, writing each Decimal as a number with all of its digits."""
    mark = uuid.uuid4().hex

    def number(item: Any) -> str:
        if isinstance(item, Decimal) and item.is_finite():
            return f"{mark}{item}{mark}"
        raise TypeError(f"{type(item).__name__} is not a JSON value")

    text = json.dumps(value, default=number, **options)
    return re.sub(f'"{mark}([^"]*){mark}"', r"\1", text)


def row_sha256(row: Any) -> str:
    """Hash one JSON value, whatever its key order or spacing in the file.

    The README documents this recipe so that other tools can repeat it.
    """
    text = dump_json(row, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_bytes(path: Path, hashes: dict[Path, str] | None) -> bytes:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise InputError([f"{path}: cannot read file: {exc}"]) from exc
    if hashes is not None:
        # Hash the bytes that are parsed: a second read could differ.
        hashes[path] = hashlib.sha256(data).hexdigest()
    return data


def read_json(path: Path, hashes: dict[Path, str] | None = None) -> Any:
    """Parse a JSON file. ``hashes`` receives the SHA-256 of its bytes."""
    try:
        text = _read_bytes(path, hashes).decode("utf-8-sig")
        return _parse(text)
    except UnicodeDecodeError as exc:
        raise InputError([f"{path}: cannot read file: {exc}"]) from exc
    except json.JSONDecodeError as exc:
        raise InputError([f"{path}:{exc.lineno}: invalid JSON: {exc.msg}"]) from exc
    except ValueError as exc:
        raise InputError([f"{path}: invalid JSON: {exc}"]) from exc


def read_jsonl(
    path: Path,
    hashes: dict[Path, str] | None = None,
    malformed: list[int] | None = None,
) -> list[tuple[str, Any]]:
    """Return ``(location, value)`` pairs. Blank lines are skipped.

    ``hashes`` receives the SHA-256 of the file's bytes. A line that is not valid
    JSON raises InputError, unless ``malformed`` is given to receive its line number.
    An object that repeats a key is not valid either.
    """
    rows: list[tuple[str, Any]] = []
    problems: list[str] = []
    # Split on "\n" only: str.splitlines() also breaks on characters such as
    # U+2028, which are legal inside JSON strings. Decode each line by itself, so
    # one cut in the middle of a character spoils only that line.
    data = _read_bytes(path, hashes).removeprefix(codecs.BOM_UTF8)
    for number, line in enumerate(data.split(b"\n"), start=1):
        if not line.strip():
            continue
        try:
            rows.append((f"{path}:{number}", _parse(line.decode("utf-8"))))
        except ValueError as exc:
            if isinstance(exc, UnicodeDecodeError):
                reason = "not UTF-8"
            else:
                reason = exc.msg if isinstance(exc, json.JSONDecodeError) else str(exc)
            if malformed is None:
                problems.append(f"{path}:{number}: invalid JSON: {reason}")
            else:
                malformed.append(number)
    if malformed and not rows:
        problems = [f"{path}: no line is valid JSON"]
    if problems:
        raise InputError(problems)
    return rows


def write_text(path: Path, text: str) -> None:
    """Replace ``path`` in one step, so readers never see a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        # A lone surrogate, legal in JSON as an escape, is written as that escape.
        with os.fdopen(
            handle, "w", encoding="utf-8", errors="backslashreplace", newline="\n"
        ) as stream:
            stream.write(text)
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def json_text(value: Any) -> str:
    return dump_json(value, indent=2, ensure_ascii=False) + "\n"


def write_json(path: Path, value: Any) -> None:
    write_text(path, json_text(value))
