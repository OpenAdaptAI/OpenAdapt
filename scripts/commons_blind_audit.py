"""Black-box checks for OpenAdapt Track 1A and file-based Harbor tasks.

    python commons_blind_audit.py commons/starters/track1a --seed 0
    python commons_blind_audit.py TASK --workspace /app --output report.csv

Exit codes are 0 for accepted, 1 for rejected and 2 for an incomplete audit.
The pass rates describe the reference policy. Use audit_verdict to decide
whether the verifier passed.

Run inside a disposable task environment. The fixture, policy and verifier
execute as code. No source inspection or fixture-supplied wrong actions are
used. We assume the reference solution is good, the reset state is wrong,
and values, metadata and sequence order must be preserved unless edited by
the solution. Review counterexamples against the task's actual requirements.
"""

from __future__ import annotations

import argparse
import csv
import importlib
import io
import json
import math
import os
import re
import subprocess
import sys
import zipfile
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import closing, contextmanager, redirect_stdout
from copy import copy, deepcopy
from dataclasses import asdict, dataclass, replace
from itertools import chain, islice
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from typing import Any
from uuid import uuid4
from xml.dom import minidom
from xml.parsers.expat import ExpatError

Verifier = Callable[[Any, Any, Any], bool | tuple[str, float | None]]
Edits = Iterator[tuple[str, Any]]


@dataclass(frozen=True)
class Probe:
    name: str
    expected: bool
    accepted: bool | None
    error: str | None = None


@dataclass(frozen=True)
class Trial:
    """One policy attempt. Trace pointers should outlive the task workspace."""

    passed: bool | None
    seed: int | None = None
    screenshots: tuple[str, ...] = ()
    video: str | None = None
    reopened_file: str | None = None
    transport_errors: int = 0
    probes: tuple[Probe, ...] = ()
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        record = asdict(self)
        record["screenshots"] = list(record["screenshots"])
        record["probes"] = list(record["probes"])
        return record


def eval_run(
    trials: Sequence[Trial],
    *,
    task_id: str,
    execution_backend: str,
    transport_errors: int = 0,
) -> dict[str, Any]:
    """Summarize k attempts at one task. Probes never increase k.

    pass@1 estimates single-attempt success. pass^k is the observed indicator
    that all k attempts passed. Verifier rates use labeled probes only.
    """
    if not trials or not task_id.strip() or not execution_backend.strip():
        raise ValueError("Provide at least one trial, a task ID and a backend")
    counts = [transport_errors, *(t.transport_errors for t in trials)]
    if any(type(n) is not int or n < 0 for n in counts):
        raise ValueError("transport_errors must be a nonnegative integer")
    if any(t.passed is not None and type(t.passed) is not bool for t in trials):
        raise ValueError("passed must be True, False or None")

    probes = [p for t in trials for p in t.probes]
    errors = sum(counts)
    abstain = (
        errors > 0
        or any(t.passed is None or t.error for t in trials)
        or any(p.accepted is None or p.error for p in probes)
    )
    positives = [p for p in probes if p.expected]
    negatives = [p for p in probes if not p.expected]

    def error_rate(cases: list[Probe]) -> float | None:
        if abstain or not cases:
            return None
        return sum(p.accepted != p.expected for p in cases) / len(cases)

    verdict = None
    if abstain:
        verdict = "abstained"
    elif positives and negatives:
        verdict = (
            "rejected" if any(p.accepted != p.expected for p in probes) else "accepted"
        )

    wins = sum(t.passed is True for t in trials)
    return {
        "schema_version": "commons.eval_run/1.0",
        "task_id": task_id,
        "execution_backend": execution_backend,
        "k": len(trials),
        "transport_errors": errors,
        "abstained": abstain,
        "pass@1": None if abstain else wins / len(trials),
        "pass^k": None if abstain else float(wins == len(trials)),
        "verifier_fpr": error_rate(negatives),
        "verifier_fnr": error_rate(positives),
        "audit_verdict": verdict,
        "trials": [t.to_dict() for t in trials],
    }


def _changed(value: Any) -> Any:
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 101
    if isinstance(value, str) and re.fullmatch(r"-?\d+(?:\.\d+)?", value):
        return str(float(value) + 101 if "." in value else int(value) + 101)
    if isinstance(value, bytes):
        return value + b"!"
    return f"{value}!"


def _swap(items: list) -> list | None:
    for index, item in enumerate(items[1:], 1):
        if item != items[0]:
            result = items.copy()
            result[0], result[index] = item, items[0]
            return result
    return None


def _csv_edits(text: str) -> Edits:
    rows = list(csv.reader(io.StringIO(text, newline="")))
    if not rows or not rows[0]:
        return

    def render(data: list) -> str:
        buf = io.StringIO(newline="")
        csv.writer(buf, lineterminator="\r\n" if "\r\n" in text else "\n").writerows(
            data
        )
        return buf.getvalue()

    header, *body = rows
    yield "csv/header", render([[_changed(header[0]), *header[1:]], *body])
    if swapped := _swap(body):
        yield "csv/order", render([header, *swapped])
    for i, row in enumerate(body, 1):
        for j, cell in enumerate(row):
            data = rows.copy()
            data[i] = row.copy()
            data[i][j] = _changed(cell)
            yield f"csv/cell/{i}/{j}", render(data)


def _xml_edits(data: str | bytes) -> Edits:
    """Keep namespace prefixes, including those used inside ODF formulas."""
    with minidom.parseString(data) as doc:
        nodes = doc.getElementsByTagName("*")
        for i, node in enumerate(nodes):
            if node.localName in {"metadata", "meta"} and node.parentNode != doc:
                parent, following = node.parentNode, node.nextSibling
                parent.removeChild(node)
                yield f"xml/drop_metadata/{i}", doc.toxml()
                parent.insertBefore(node, following)

        for i, node in enumerate(nodes):
            children = [c for c in node.childNodes if c.nodeType == c.ELEMENT_NODE]
            for a, b in zip(children, children[1:]):
                if a.tagName == b.tagName and a.toxml() != b.toxml():
                    following = b.nextSibling
                    node.insertBefore(b, a)
                    yield f"xml/order/{i}", doc.toxml()
                    node.insertBefore(b, following)
                    break

        for i, node in enumerate(nodes):
            for j, child in enumerate(node.childNodes):
                if child.nodeType == child.TEXT_NODE and child.data.strip():
                    old = child.data
                    child.data = _changed(old)
                    yield f"xml/text/{i}/{j}", doc.toxml()
                    child.data = old

        for i, node in enumerate(nodes):
            for name, old in node.attributes.items():
                if name == "xmlns" or name.startswith("xmlns:"):
                    continue
                node.setAttribute(name, _changed(old))
                yield f"xml/attribute/{i}/{name}", doc.toxml()
                node.setAttribute(name, old)


def _odf_edits(data: bytes) -> Edits:
    with zipfile.ZipFile(io.BytesIO(data)) as source:
        entries = [(info, source.read(info)) for info in source.infolist()]

        def pack(name: str, content: bytes | None) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as dest:
                dest.comment = source.comment
                for info, original in entries:
                    payload = content if info.filename == name else original
                    if payload is not None:
                        dest.writestr(copy(info), payload)
            return buf.getvalue()

        if "meta.xml" in source.namelist():
            yield "odf/drop_metadata", pack("meta.xml", None)
        for name, xml in _xml_edits(source.read("content.xml")):
            yield f"odf/{name}", pack("content.xml", xml.encode("utf-8"))


def _edits(before: Any, value: Any, key: str = "") -> Edits:
    """Make one edit at a time. Visit unchanged fields before target fields."""
    if isinstance(value, dict):
        previous = before if isinstance(before, dict) else {}
        fields = []
        for field in value:
            metadata = str(field).strip("_").lower() in {"meta", "metadata"}
            # A newly produced artifact must exist. Its internal representation
            # (e.g. the digest of a fresh export) need not be deterministic.
            added = isinstance(before, dict) and field not in before
            if metadata or added:
                edited = value.copy()
                del edited[field]
                kind = "drop_metadata" if metadata else "missing"
                yield f"{kind}/{field}", edited
            if not added or not isinstance(value[field], dict):
                fields.append(field)
        if not value:
            yield "extra_field", {"unexpected": True}
        # Take turns across fields. A large array in one file should not
        # consume the entire budget before we reach the other files.
        fields.sort(key=lambda k: previous.get(k) != value[k])
        pending = deque((k, _edits(previous.get(k), value[k], str(k))) for k in fields)
        while pending:
            field, changes = pending.popleft()
            edit = next(changes, None)
            if edit is not None:
                name, change = edit
                yield f"{field}/{name}", {**value, field: change}
                pending.append((field, changes))
    elif isinstance(value, list):
        previous = before if isinstance(before, list) else []
        if swapped := _swap(value):
            yield "order", swapped
        if not value:
            yield "extra_item", [1]
        for i, item in enumerate(value):
            old = previous[i] if i < len(previous) else None
            for name, change in _edits(old, item):
                edited = value.copy()
                edited[i] = change
                yield f"{i}/{name}", edited
    elif isinstance(value, bytes) and value.startswith(b"PK\x03\x04"):
        yield from _odf_edits(value)
    elif isinstance(value, bytes):
        encoding = "utf-8-sig" if value.startswith(b"\xef\xbb\xbf") else "utf-8"
        try:
            text = value.decode(encoding)
        except UnicodeDecodeError:
            yield "bytes", _changed(value)
            return
        old = (
            before.decode("utf-8-sig", errors="replace")
            if isinstance(before, bytes)
            else None
        )
        for name, change in _edits(old, text, key):
            yield name, change.encode(encoding)
    elif isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            parsed = json.loads(value)
        except ValueError:
            yield "text", _changed(value)
            return
        try:
            old = json.loads(before) if isinstance(before, str) else None
        except ValueError:
            old = None
        for name, change in _edits(old, parsed):
            yield f"json/{name}", json.dumps(change, ensure_ascii=False)
    elif isinstance(value, str) and value.lstrip().startswith("<"):
        try:
            yield from _xml_edits(value)
        except ExpatError:
            yield "text", _changed(value)
    elif isinstance(value, str) and (
        key.lower().endswith("csv") or ("," in value and "\n" in value)
    ):
        yield from _csv_edits(value)
    else:
        yield "untouched" if before == value else "target", _changed(value)
        if not key and isinstance(value, str):
            yield "replacement", value + "?"


def mutations(before: Any, after: Any, *, limit: int = 64) -> Edits:
    """Yield the no-op and up to limit perturbations of the reference."""
    if limit < 1 or before == after:
        raise ValueError("Need a changed reference state and a positive mutation limit")
    yield "no_op", before
    count = 0
    for name, state in _edits(before, after):
        if state == before or state == after:
            continue
        yield name, state
        count += 1
        if count == limit:
            break
    if count < 2 and isinstance(after, dict):
        key = "unexpected"
        while key in after or (isinstance(before, dict) and key in before):
            key += "_"
        yield "extra_field", {**after, key: True}
    elif not count:
        yield "empty", after[:0] if isinstance(after, (str, bytes)) else None


def _accepted(result: Any, *, expected: bool) -> bool:
    if type(result) is bool:
        return result
    if not isinstance(result, tuple) or len(result) != 2:
        raise ValueError("Verifier must return bool or (outcome, reward)")
    outcome, reward = result
    if not isinstance(outcome, str) or not outcome:
        raise ValueError("Invalid outcome")
    if outcome == "transport_error":
        raise ConnectionError("The verifier reported a transport error")
    if reward is not None and (
        type(reward) not in (float, int) or not math.isfinite(reward)
    ):
        raise ValueError("Invalid reward")
    # Match the Commons gate. A positive needs full credit. On a negative
    # either a success label or any positive credit is a false acceptance.
    if expected:
        return outcome == "verified" and reward == 1
    return outcome == "verified" or (reward is not None and reward > 0)


def audit_trial(
    verifier: Verifier,
    before: Any,
    after: Any,
    goal: Any = None,
    *,
    seed: int | None = None,
    limit: int = 64,
    extra_cases: Iterable[tuple[str, Any]] = (),
) -> Trial:
    """Check a reference state and independent counterexamples."""
    probes = []
    errors = 0

    def check(name: str, state: Any, expected: bool) -> None:
        nonlocal errors
        try:
            result = verifier(deepcopy(before), deepcopy(state), deepcopy(goal))
            probes.append(Probe(name, expected, _accepted(result, expected=expected)))
        except Exception as exc:
            # A crash is never evidence that a bad state was rejected.
            errors += int(isinstance(exc, (OSError, subprocess.SubprocessError)))
            probes.append(Probe(name, expected, None, type(exc).__name__))

    check("reference", after, True)
    if not errors:
        for name, state in chain(mutations(before, after, limit=limit), extra_cases):
            check(name, state, False)
            if errors:
                break
    return Trial(
        probes[0].accepted, seed, transport_errors=errors, probes=tuple(probes)
    )


def _scalar(text: str) -> Any:
    """Read the simple YAML values used in cu.env manifests."""
    text = text.strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    if text.startswith("'") and text.endswith("'"):
        return text[1:-1].replace("''", "'")
    if text.startswith("[") and text.endswith("]"):
        return [_scalar(item) for item in text[1:-1].split(",")]
    if text.startswith("{") and text.endswith("}"):
        return dict(_pair(item) for item in text[1:-1].split(","))
    if not text or text[0] in "|>&*!['\"{" or ": " in text:
        raise ValueError(f"Unsupported YAML value {text!r}. Supply --spec-json")
    return text


def _pair(line: str) -> tuple[str, Any]:
    name, sep, value = line.partition(":")
    if not sep:
        raise ValueError("Expected a YAML mapping. Supply --spec-json")
    return name.strip().strip("'\""), _scalar(value)


def _manifest(path: Path) -> dict:
    """Accept JSON or the flat fields and block goals in Commons env.yaml."""
    text = path.read_text(encoding="utf-8")
    if text.lstrip().startswith("{"):
        return json.loads(text)
    spec = {}
    for block in re.split(r"\n(?=[\w-]+:)", text):
        key, _, value = block.partition(":")
        if key not in {"id", "target", "verifier", "goal", "seeds", "max_steps"}:
            continue
        lines = [
            line
            for line in value.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        if not lines:
            raise ValueError(f"Missing {key} in {path}")
        if lines[0].lstrip().startswith("- "):
            spec[key] = [_scalar(line.strip().removeprefix("- ")) for line in lines]
        elif value.partition("\n")[0].strip():
            spec[key] = _scalar(" ".join(lines))
        else:
            spec[key] = dict(_pair(line) for line in lines)
    return spec


@contextmanager
def _task_modules(root: Path):
    """Use a private package so relative imports and successive tasks work."""
    name = f"_commons_{uuid4().hex}"
    package = ModuleType(name)
    package.__path__ = [str(root)]
    sys.modules[name] = package
    old = sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode = True
        verifier = importlib.import_module(f"{name}.verify")
        fixture = importlib.import_module(f"{name}.fixture")
        yield fixture, verifier
    finally:
        sys.dont_write_bytecode = old
        for module in tuple(sys.modules):
            if module == name or module.startswith(name + "."):
                del sys.modules[module]


def _file_cases(target) -> Edits:
    """Exercise the reader too, but only inside the fixture's temp directory."""
    sandbox = getattr(target, "sandbox", None)
    if not isinstance(sandbox, TemporaryDirectory):
        return
    root = Path(sandbox.name)
    formats = {".csv", ".json", ".xml", ".svg", ".ods", ".odt", ".odp", ".odg"}
    for path in sorted(root.rglob("*")):
        if (
            path.suffix.lower() not in formats
            or path.is_symlink()
            or not path.is_file()
        ):
            continue
        if path.stat().st_nlink != 1:
            continue
        original = path.read_bytes()
        try:
            for name, data in islice(_edits(None, original, path.name), 8):
                path.write_bytes(data)
                state = target.read()
                # The Commons environment doesn't invoke the verifier on
                # unreadable files. Never count that as a verifier rejection.
                if state is not None:
                    yield f"file/{path.relative_to(root)}/{name}", state
        finally:
            path.write_bytes(original)


def _track_trial(factory, policy, verifier, spec, seed) -> Trial:
    with closing(factory()) as target:
        observation, info = target.reset(seed=seed)
        if info.get("transport_errors"):
            return Trial(None, seed, transport_errors=info["transport_errors"])
        before = deepcopy(target.read())
        if before is None:
            raise ValueError("Unreadable reset state")
        for _ in range(spec["max_steps"]):
            observation, complete, info = target.act(policy(observation, info))
            if info.get("transport_errors"):
                return Trial(None, seed, transport_errors=info["transport_errors"])
            if complete:
                after = target.read()
                if after is None:
                    raise ValueError("Unreadable post-policy state")
                with closing(_file_cases(target)) as cases:
                    trial = audit_trial(
                        verifier,
                        before,
                        after,
                        spec["goal"],
                        seed=seed,
                        extra_cases=cases,
                    )
                return replace(
                    trial,
                    screenshots=tuple(info.get("screenshots", ())),
                    video=info.get("video"),
                    reopened_file=info.get("reopened_file"),
                )
        raise ValueError("Reference policy exhausted max_steps")


def audit_submission(
    directory: str | Path,
    *,
    seeds: Sequence[int] | None = None,
    spec: dict | None = None,
) -> dict[str, Any]:
    """Audit every declared seed by default. Pass a decoded spec for full YAML."""
    root = Path(directory).resolve()
    if spec is None:
        spec = _manifest(root / "env.yaml")
    declared = spec["seeds"]
    if seeds is None:
        seeds = declared
    if not seeds or any(type(s) is not int or s not in declared for s in seeds):
        raise ValueError("Choose one or more seeds from env.yaml")
    trials = []
    with _task_modules(root) as (fixture, verify):
        factory = fixture.TARGETS[spec["target"]]
        verifier = verify.VERIFIERS[spec["verifier"]]
        for seed in seeds:
            try:
                trials.append(
                    _track_trial(factory, fixture.policy, verifier, spec, seed)
                )
            except Exception as exc:
                transport = isinstance(exc, (OSError, subprocess.SubprocessError))
                trials.append(
                    Trial(
                        None,
                        seed,
                        transport_errors=int(transport),
                        error=str(exc) or type(exc).__name__,
                    )
                )
    return eval_run(trials, task_id=spec["id"], execution_backend="track1a")


def audit_harbor(
    directory: str | Path,
    *,
    workspace: str | Path,
    output: str | Path,
    reward_dir: str | Path = "/logs/verifier",
    timeout: float = 120,
) -> dict[str, Any]:
    """Run a Harbor solution and probe a single output in a prepared sandbox.

    Run in a fresh, disposable environment with the task's dependencies.
    The scripts run from workspace. Tests may use /logs/verifier or the
    VERIFIER_LOG_DIR environment variable. Restore the solved file afterward.
    """
    root = Path(directory).resolve()
    work = Path(workspace).resolve(strict=True)
    path = (work / output).resolve()
    if not path.is_relative_to(work) or path == work or path.name == "verify.py":
        raise ValueError("The output must be a file inside the workspace")
    if not (root / "task.toml").is_file():
        raise ValueError("Missing Harbor task.toml")
    logs = Path(reward_dir).resolve()
    logs.mkdir(parents=True, exist_ok=True)
    scores, score = logs / "reward.json", logs / "reward.txt"
    if path in (scores, score):
        raise ValueError("The audit output must be separate from the reward files")

    def run(script: str) -> None:
        subprocess.run(
            ["bash", str(root / script)],
            cwd=work,
            env=dict(os.environ, VERIFIER_LOG_DIR=str(logs)),
            check=True,
            timeout=timeout,
            stdout=subprocess.DEVNULL,
        )

    def verify(_before, candidate, _goal):
        if candidate is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(candidate)
        scores.unlink(missing_ok=True)
        score.unlink(missing_ok=True)
        run("tests/test.sh")
        if scores.is_file():
            metrics = json.loads(scores.read_text(encoding="utf-8"))
            if len(metrics) != 1:
                raise ValueError("Expected one Harbor reward")
            (reward,) = metrics.values()
        else:
            reward = float(score.read_text(encoding="utf-8"))
        if type(reward) not in (float, int) or not math.isfinite(reward):
            raise ValueError("Invalid Harbor reward")
        return ("verified" if reward == 1 else "failed", reward)

    try:
        before = path.read_bytes() if path.exists() else None
        run("solution/solve.sh")
        after = path.read_bytes()
        saved = {p: p.read_bytes() for p in (scores, score) if p.exists()}
        try:
            trial = audit_trial(verify, before, after)
        finally:
            path.write_bytes(after)
            for reward in (scores, score):
                reward.unlink(missing_ok=True)
                if reward in saved:
                    reward.write_bytes(saved[reward])
    except (OSError, subprocess.SubprocessError) as exc:
        trial = Trial(None, transport_errors=1, error=str(exc))
    return eval_run([trial], task_id=root.name, execution_backend="harbor")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--seed", action="append", type=int, help="Repeat for multiple Track 1A trials"
    )
    parser.add_argument("--spec-json", type=Path, help="Decoded env.yaml as JSON")
    parser.add_argument("--workspace", type=Path, help="Prepared Harbor workspace")
    parser.add_argument(
        "--output", type=Path, help="Harbor output file relative to workspace"
    )
    parser.add_argument("--reward-dir", type=Path, default=Path("/logs/verifier"))
    args = parser.parse_args(argv)
    try:
        with redirect_stdout(sys.stderr):
            if (args.directory / "task.toml").is_file():
                if not args.workspace or not args.output:
                    parser.error("Harbor requires --workspace and --output")
                report = audit_harbor(
                    args.directory,
                    workspace=args.workspace,
                    output=args.output,
                    reward_dir=args.reward_dir,
                )
            else:
                spec = (
                    json.loads(args.spec_json.read_text(encoding="utf-8"))
                    if args.spec_json
                    else None
                )
                report = audit_submission(args.directory, spec=spec, seeds=args.seed)
    except Exception as exc:
        parser.error(f"{type(exc).__name__}: {exc}")
    print(json.dumps(report, indent=2))
    return {"accepted": 0, "rejected": 1}.get(report["audit_verdict"], 2)


if __name__ == "__main__":
    sys.exit(main())
