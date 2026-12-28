#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml>=6.0", "cryptography>=42.0"]
# ///
"""Compile a no-code raw fixture drop (`commons/raw/<slug>/`) into a validated Commons submission.

Reads a raw drop directory containing:
  - `spec.md` (task instruction, target app, plain-English post-save checks)
  - `s_0.<ext>` (synthetic starting file)
  - `expected_output.<ext>` (expected post-save file)
  - `wrong_output.<ext>` (planted wrong output)

Generates:
  - `env.yaml` (`format: cu.env/1.0`, `maturity: fixture_tested`, 10 seeds)
  - `fixture.py` (multi-seed sandboxed target, golden `policy`, `WRONG_ACTION`, and
    `WRONG_ACTIONS` with 3 distinct wrong-state controls)
  - `verify.py` (strict verifier accepting exact expected state and rejecting unmodified
    `s_0` plus all 3 wrong-state controls)

By default, invokes local `$0` Claude Code (`claude -p --model sonnet`) with paid API
keys stripped (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `GEMINI_API_KEY`).
Pass `--dry-run` (or `--deterministic`) for zero-LLM deterministic compilation of CSV/JSON
packs, validate everything through `scripts/commons_ci_gate.py`, and optionally create a
draft PR commit with a `Co-authored-by: <contributor>` trailer.

Usage:
    uv run scripts/commons_compile_raw.py commons/raw/<slug> --out commons/submissions/<slug> --dry-run
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import commons_ci_gate as gate  # noqa: E402

STRIPPED_API_KEYS = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
)


def parse_spec_md(spec_path: Path, slug: str) -> dict[str, str]:
    """Parse lightweight key/value metadata and post-save checks from spec.md."""
    text = spec_path.read_text(encoding="utf-8")
    app = "libreoffice-calc"
    instruction = ""
    for line in text.splitlines():
        stripped = line.strip()
        m_app = re.match(r"^(?:-\s*)?app\s*:\s*(.+)$", stripped, re.IGNORECASE)
        if m_app:
            app = m_app.group(1).strip().strip("`")
        m_ins = re.match(r"^(?:-\s*)?instruction\s*:\s*(.+)$", stripped, re.IGNORECASE)
        if m_ins:
            instruction = m_ins.group(1).strip()
    if not instruction:
        # Fallback to first non-heading prose line.
        for line in text.splitlines():
            s = line.strip()
            if s and not s.startswith("#") and ":" not in s.split()[0]:
                instruction = s
                break
    if not instruction:
        instruction = f"Apply the specified edits to complete {slug}."
    return {
        "id": f"{slug}-v1",
        "app": app,
        "instruction": instruction,
        "raw_spec": text,
    }


def discover_raw_files(raw_dir: Path) -> tuple[Path, Path, Path, Path]:
    """Locate spec.md, s_0.*, expected_output.*, and wrong_output.* in raw_dir."""
    if not raw_dir.is_dir():
        raise gate.GateError(f"Raw drop directory not found: {raw_dir}")
    spec_path = raw_dir / "spec.md"
    if not spec_path.is_file():
        raise gate.GateError(f"Missing spec.md in {raw_dir}")

    def _find_one(prefix: str) -> Path:
        matches = sorted(
            p for p in raw_dir.iterdir() if p.is_file() and p.stem == prefix
        )
        if not matches:
            raise gate.GateError(f"Missing {prefix}.* file in {raw_dir}")
        return matches[0]

    s0 = _find_one("s_0")
    expected = _find_one("expected_output")
    wrong = _find_one("wrong_output")
    if not (s0.suffix == expected.suffix == wrong.suffix):
        raise gate.GateError(
            f"Mismatched extensions in {raw_dir}: "
            f"{s0.name}, {expected.name}, {wrong.name}"
        )
    return spec_path, s0, expected, wrong


def _compile_deterministic_csv(
    meta: dict[str, str],
    s0_text: str,
    expected_text: str,
    wrong_text: str,
    out_dir: Path,
) -> None:
    s0_rows = list(csv.DictReader(io.StringIO(s0_text)))
    exp_rows = list(csv.DictReader(io.StringIO(expected_text)))
    wrong_rows = list(csv.DictReader(io.StringIO(wrong_text)))
    if not s0_rows or not exp_rows or not wrong_rows:
        raise gate.GateError(
            "CSV raw drop files must contain a header and at least one row"
        )
    fieldnames = list(s0_rows[0].keys())
    if list(exp_rows[0].keys()) != fieldnames:
        raise gate.GateError("expected_output.csv columns must match s_0.csv")

    # Build 3 distinct wrong-state controls:
    # 1. Contributor's wrong_output.csv
    # 2. Unmodified s_0.csv (no-op)
    # 3. Partial edit (only first differing field applied, or mutated value)
    partial_rows = [dict(r) for r in s0_rows]
    changed_positions: list[tuple[int, str, str]] = []
    for idx, (r0, r1) in enumerate(zip(s0_rows, exp_rows)):
        for col in fieldnames:
            if r0.get(col) != r1.get(col):
                changed_positions.append((idx, col, str(r1.get(col, ""))))
    if len(changed_positions) >= 2:
        idx0, col0, val0 = changed_positions[0]
        partial_rows[idx0][col0] = val0
    elif changed_positions:
        idx0, col0, val0 = changed_positions[0]
        partial_rows[idx0][col0] = f"{val0}_partial_wrong"
    else:
        raise gate.GateError("expected_output.csv is identical to s_0.csv")

    if partial_rows == exp_rows:
        partial_rows[0][fieldnames[-1]] = f"{partial_rows[0][fieldnames[-1]]}_wrong"

    env_spec = {
        "format": "cu.env/1.0",
        "id": meta["id"],
        "track": "1a",
        "app": meta["app"],
        "maturity": "fixture_tested",
        "instruction": meta["instruction"],
        "target": "compiled_csv_target",
        "verifier": "exact_csv_state",
        "seeds": list(range(10)),
        "max_steps": 1,
        "goal": {"expected_rows": exp_rows},
    }
    (out_dir / "env.yaml").write_text(
        yaml.safe_dump(env_spec, sort_keys=False), encoding="utf-8"
    )

    fixture_code = f'''"""Compiled multi-seed CSV fixture generated from raw no-code spec."""

from __future__ import annotations

import copy
import csv
from pathlib import Path
from tempfile import TemporaryDirectory

FIELDNAMES = {fieldnames!r}
BASE_S0_ROWS = {s0_rows!r}
EXPECTED_ROWS = {exp_rows!r}
WRONG_FROM_PACK = {wrong_rows!r}
WRONG_PARTIAL = {partial_rows!r}


class CompiledCsvTarget:
    """Isolated TemporaryDirectory CSV workspace with deterministic seed tag."""

    sandbox: TemporaryDirectory[str] | None = None

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict, dict]:
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_raw_csv_")
        self.root = Path(self.sandbox.name)
        self.csv_path = self.root / "sheet.csv"
        self.seed_path = self.root / "seed.txt"
        self.seed = seed
        self.seed_path.write_text(str(seed), encoding="utf-8")
        self._write_rows(copy.deepcopy(BASE_S0_ROWS))
        return {{"csv_path": str(self.csv_path), "seed": seed, "rows": self.read()}}, {{}}

    def _write_rows(self, rows: list[dict[str, str]]) -> None:
        with self.csv_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
            writer.writeheader()
            writer.writerows(rows)

    def read(self) -> list[dict[str, str]] | None:
        try:
            with self.csv_path.open("r", encoding="utf-8", newline="") as f:
                return [dict(row) for row in csv.DictReader(f)]
        except OSError:
            return None

    def act(self, action: dict) -> tuple[list[dict[str, str]] | None, bool, dict]:
        rows = action.get("rows")
        if not isinstance(rows, list):
            return None, True, {{}}
        self._write_rows(rows)
        return self.read(), True, {{}}


TARGETS = {{"compiled_csv_target": CompiledCsvTarget}}

WRONG_ACTION = {{"rows": copy.deepcopy(WRONG_FROM_PACK)}}
WRONG_ACTIONS = [
    {{"rows": copy.deepcopy(WRONG_FROM_PACK)}},
    {{"rows": copy.deepcopy(BASE_S0_ROWS)}},
    {{"rows": copy.deepcopy(WRONG_PARTIAL)}},
]


def policy(observation: dict, info: dict) -> dict:
    """Reference policy producing the compiled expected output."""
    return {{"rows": copy.deepcopy(EXPECTED_ROWS)}}
'''
    (out_dir / "fixture.py").write_text(fixture_code, encoding="utf-8")

    verify_code = '''"""Compiled deterministic CSV verifier generated from raw no-code spec."""

from __future__ import annotations


def exact_csv_state(
    before: list[dict[str, str]] | None,
    after: list[dict[str, str]] | None,
    goal: dict,
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None
    expected = goal.get("expected_rows")
    if before == expected:
        return "failed_platform", None
    if after == before:
        return "halted_before_effect", 0.0
    if after == expected:
        return "verified", 1.0
    return "wrong_effect", 0.0


VERIFIERS = {"exact_csv_state": exact_csv_state}
'''
    (out_dir / "verify.py").write_text(verify_code, encoding="utf-8")


def _compile_deterministic_json(
    meta: dict[str, str],
    s0_text: str,
    expected_text: str,
    wrong_text: str,
    out_dir: Path,
) -> None:
    s0_obj = json.loads(s0_text)
    exp_obj = json.loads(expected_text)
    wrong_obj = json.loads(wrong_text)
    if (
        not isinstance(s0_obj, dict)
        or not isinstance(exp_obj, dict)
        or not isinstance(wrong_obj, dict)
    ):
        raise gate.GateError("JSON raw drop files must be JSON objects")
    if s0_obj == exp_obj:
        raise gate.GateError("expected_output.json is identical to s_0.json")

    partial_obj = dict(s0_obj)
    diff_keys = [k for k in exp_obj if exp_obj.get(k) != s0_obj.get(k)]
    if len(diff_keys) >= 2:
        k0 = diff_keys[0]
        partial_obj[k0] = exp_obj[k0]
    else:
        partial_obj["__wrong_control__"] = True

    env_spec = {
        "format": "cu.env/1.0",
        "id": meta["id"],
        "track": "1a",
        "app": meta["app"],
        "maturity": "fixture_tested",
        "instruction": meta["instruction"],
        "target": "compiled_json_target",
        "verifier": "exact_json_state",
        "seeds": list(range(10)),
        "max_steps": 1,
        "goal": exp_obj,
    }
    (out_dir / "env.yaml").write_text(
        yaml.safe_dump(env_spec, sort_keys=False), encoding="utf-8"
    )

    fixture_code = f'''"""Compiled multi-seed JSON fixture generated from raw no-code spec."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory

BASE_S0 = {s0_obj!r}
EXPECTED = {exp_obj!r}
WRONG_FROM_PACK = {wrong_obj!r}
WRONG_PARTIAL = {partial_obj!r}


class CompiledJsonTarget:
    """Isolated TemporaryDirectory JSON workspace."""

    sandbox: TemporaryDirectory[str] | None = None

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict, dict]:
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_raw_json_")
        self.root = Path(self.sandbox.name)
        self.json_path = self.root / "state.json"
        self.seed = seed
        self.json_path.write_text(
            json.dumps(BASE_S0, indent=2, sort_keys=True) + "\\n", encoding="utf-8"
        )
        return {{"json_path": str(self.json_path), "seed": seed, "state": self.read()}}, {{}}

    def read(self) -> dict | None:
        try:
            data = json.loads(self.json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def act(self, action: dict) -> tuple[dict | None, bool, dict]:
        self.json_path.write_text(
            json.dumps(action, indent=2, sort_keys=True) + "\\n", encoding="utf-8"
        )
        return self.read(), True, {{}}


TARGETS = {{"compiled_json_target": CompiledJsonTarget}}

WRONG_ACTION = copy.deepcopy(WRONG_FROM_PACK)
WRONG_ACTIONS = [
    copy.deepcopy(WRONG_FROM_PACK),
    copy.deepcopy(BASE_S0),
    copy.deepcopy(WRONG_PARTIAL),
]


def policy(observation: dict, info: dict) -> dict:
    """Reference policy producing the compiled expected output."""
    return copy.deepcopy(EXPECTED)
'''
    (out_dir / "fixture.py").write_text(fixture_code, encoding="utf-8")

    verify_code = '''"""Compiled deterministic JSON verifier generated from raw no-code spec."""

from __future__ import annotations


def exact_json_state(before: dict | None, after: dict | None, goal: dict) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None
    if before == goal:
        return "failed_platform", None
    if after == before:
        return "halted_before_effect", 0.0
    if after == goal:
        return "verified", 1.0
    return "wrong_effect", 0.0


VERIFIERS = {"exact_json_state": exact_json_state}
'''
    (out_dir / "verify.py").write_text(verify_code, encoding="utf-8")


def _try_compile_with_claude(
    meta: dict[str, str],
    s0_path: Path,
    expected_path: Path,
    wrong_path: Path,
    out_dir: Path,
) -> bool:
    """Invoke local $0 Claude Code CLI (paid API keys stripped) to synthesize task files."""
    claude_bin = shutil.which("claude") or (
        "/Users/abrichr/.local/bin/claude"
        if Path("/Users/abrichr/.local/bin/claude").is_file()
        else None
    )
    if not claude_bin:
        return False

    prompt = (
        "Generate an OpenAdapt Commons Track 1A submission as a single JSON object with keys "
        "'env_yaml', 'fixture_py', and 'verify_py'. "
        "Include 10 seeds, TARGETS, policy(obs, info), WRONG_ACTION, WRONG_ACTIONS (3 distinct "
        "wrong-state controls), and VERIFIERS. Output raw JSON only.\n\n"
        f"Spec:\n{meta['raw_spec']}\n\n"
        f"s_0 ({s0_path.name}):\n{s0_path.read_text(encoding='utf-8')}\n\n"
        f"expected_output ({expected_path.name}):\n{expected_path.read_text(encoding='utf-8')}\n\n"
        f"wrong_output ({wrong_path.name}):\n{wrong_path.read_text(encoding='utf-8')}\n"
    )
    clean_env = {k: v for k, v in os.environ.items() if k not in STRIPPED_API_KEYS}
    try:
        proc = subprocess.run(
            [claude_bin, "-p", "--model", "sonnet", prompt],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=clean_env,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0 or not proc.stdout.strip():
        return False

    raw = proc.stdout.strip()
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return False
    try:
        bundle = json.loads(match.group(0))
    except json.JSONDecodeError:
        return False
    if not all(
        isinstance(bundle.get(k), str) for k in ("env_yaml", "fixture_py", "verify_py")
    ):
        return False

    (out_dir / "env.yaml").write_text(bundle["env_yaml"], encoding="utf-8")
    (out_dir / "fixture.py").write_text(bundle["fixture_py"], encoding="utf-8")
    (out_dir / "verify.py").write_text(bundle["verify_py"], encoding="utf-8")
    return True


def build_commit_message(slug: str, contributor: str) -> str:
    return (
        f"feat(commons): compile raw task {slug}\n\n"
        f"Compiled from commons/raw/{slug} and validated with scripts/commons_ci_gate.py.\n\n"
        f"Co-authored-by: {contributor}\n"
    )


def compile_raw_drop(
    raw_dir: Path,
    out_dir: Path,
    *,
    contributor: str = "Commons Contributor <commons@example.com>",
    dry_run: bool = False,
    commit: bool = False,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Compile raw_dir -> out_dir, validate via commons_ci_gate, and prepare draft commit info."""
    raw_dir = raw_dir.resolve()
    out_dir = out_dir.resolve()
    slug = raw_dir.name
    spec_path, s0_path, expected_path, wrong_path = discover_raw_files(raw_dir)
    meta = parse_spec_md(spec_path, slug)

    out_dir.mkdir(parents=True, exist_ok=True)
    compiler_used = "deterministic"

    if not dry_run and _try_compile_with_claude(
        meta, s0_path, expected_path, wrong_path, out_dir
    ):
        try:
            gate_res = gate.validate_track_1a(out_dir, resets=10)
            compiler_used = "claude-code-sonnet"
        except Exception:
            compiler_used = "deterministic-fallback"
            gate_res = None
    else:
        gate_res = None

    if gate_res is None:
        ext = s0_path.suffix.lower()
        if ext == ".csv":
            _compile_deterministic_csv(
                meta,
                s0_path.read_text(encoding="utf-8"),
                expected_path.read_text(encoding="utf-8"),
                wrong_path.read_text(encoding="utf-8"),
                out_dir,
            )
        elif ext == ".json":
            _compile_deterministic_json(
                meta,
                s0_path.read_text(encoding="utf-8"),
                expected_path.read_text(encoding="utf-8"),
                wrong_path.read_text(encoding="utf-8"),
                out_dir,
            )
        else:
            raise gate.GateError(
                f"Deterministic compiler supports .csv and .json (got {ext!r}); "
                "run without --dry-run using local Claude Code for other formats."
            )
        gate_res = gate.validate_track_1a(out_dir, resets=10)

    if gate_res.get("wrong_states_checked", 0) < 3:
        raise gate.GateError(
            f"Compiled task must verify at least 3 wrong-state controls "
            f"(checked {gate_res.get('wrong_states_checked', 0)})"
        )

    commit_msg = build_commit_message(slug, contributor)
    commit_sha: str | None = None
    if commit:
        git_root = (repo_root or gate.REPO_ROOT).resolve()
        rel_out = out_dir.relative_to(git_root).as_posix()
        subprocess.run(["git", "add", rel_out], cwd=git_root, check=True)
        subprocess.run(["git", "commit", "-m", commit_msg], cwd=git_root, check=True)
        commit_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=git_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    return {
        "slug": slug,
        "raw_dir": str(raw_dir),
        "out_dir": str(out_dir),
        "compiler": compiler_used,
        "gate_result": gate_res,
        "contributor": contributor,
        "commit_message": commit_msg,
        "commit_sha": commit_sha,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        prog="commons_compile_raw.py",
        description="Compile a no-code commons/raw/<slug>/ pack into a validated Commons submission.",
    )
    parser.add_argument(
        "raw_dir", type=Path, help="Path to raw drop folder (commons/raw/<slug>)."
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="Output submission directory (default: commons/submissions/<slug>).",
    )
    parser.add_argument(
        "--contributor",
        default="Commons Contributor <commons@example.com>",
        help="Contributor Name <email> for the Co-authored-by trailer.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Use deterministic offline compilation without invoking Claude Code.",
    )
    parser.add_argument(
        "--commit",
        action="store_true",
        help="Stage and commit the compiled submission with a Co-authored-by trailer.",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        help="Write structured compilation summary JSON to this path.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    out_dir = args.out or (
        gate.REPO_ROOT / "commons" / "submissions" / args.raw_dir.name
    )
    try:
        summary = compile_raw_drop(
            args.raw_dir,
            out_dir,
            contributor=args.contributor,
            dry_run=args.dry_run,
            commit=args.commit,
        )
    except Exception as exc:
        print(f"FAIL {args.raw_dir}: {exc}", file=sys.stderr)
        return 1

    if args.json_out is not None:
        args.json_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    gr = summary["gate_result"]
    print(
        f"COMPILED [{summary['compiler']}] {args.raw_dir} -> {out_dir} "
        f"(task_id={gr['task_id']}, resets={gr['resets_passed']}, "
        f"wrong_states_rejected={gr['wrong_states_checked']})"
    )
    print(f"DRAFT COMMIT TRAILER: Co-authored-by: {summary['contributor']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
