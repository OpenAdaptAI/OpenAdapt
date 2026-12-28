"""Black-box checks for OpenAdapt Track 1A and file-based Harbor tasks.

    python commons_blind_audit.py commons/starters/track1a --seed 0
    python commons_blind_audit.py TASK --workspace /app --output report.csv

Exit codes are 0 for accepted, 1 for rejected and 2 for an incomplete audit.
The pass rates describe the reference policy. Use audit_verdict to decide
whether the verifier passed.

Run inside a disposable task environment. The fixture, policy and verifier
execute as code. No source inspection or fixture-supplied wrong actions are
used. We assume the reference solution is good, the reset state is wrong,
and values and metadata must be preserved unless edited by the solution.
Review counterexamples against the task's actual requirements.

Whether order matters depends on the task, so a swap of two rows or siblings
is an unlabeled_challenge. It never changes audit_verdict. The report sets
review_required and lists each swap with the verifier's answer.

A reward strictly between 0 and 1 is a partial_reward. As in
commons_harbor.py, it is not a pass: a reference that earns it is rejected and
a wrong state that earns it was not accepted. The report counts them. The
Commons gate is stricter and wants exactly 0 for its planted wrong states.

Large inputs are sampled. Rows, items and XML nodes are drawn from the whole
file in a random order fixed by the seed, never just from the top.
"""

from __future__ import annotations

import argparse
import csv
import importlib
import io
import json
import math
import os
import random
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
from typing import Any, NamedTuple
from uuid import uuid4
from xml.dom import minidom
from xml.parsers.expat import ExpatError

Verifier = Callable[[Any, Any, Any], bool | tuple[str, float | None]]
UNLABELED = "unlabeled_challenge"


class Edit(NamedTuple):
    name: str
    state: Any
    # True when the task alone decides whether this state is wrong.
    unlabeled: bool = False


Edits = Iterator[Edit]


@dataclass(frozen=True)
class Probe:
    """One verifier call. expected is None only for an unlabeled_challenge."""

    name: str
    expected: bool | None
    accepted: bool | None
    error: str | None = None
    label: str = "labeled"
    reward_class: str | None = None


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
    positives = [p for p in probes if p.expected is True]
    negatives = [p for p in probes if p.expected is False]
    unlabeled = [
        {"seed": t.seed, "probe": p.name, "accepted": p.accepted}
        for t in trials
        for p in t.probes
        if p.label == UNLABELED
    ]

    def error_rate(cases: list[Probe]) -> float | None:
        if abstain or not cases:
            return None
        return sum(p.accepted != p.expected for p in cases) / len(cases)

    verdict = None
    if abstain:
        verdict = "abstained"
    elif positives and negatives:
        verdict = (
            "rejected"
            if any(p.accepted != p.expected for p in positives + negatives)
            else "accepted"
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
        "review_required": bool(unlabeled),
        "unlabeled_challenges": unlabeled,
        "partial_rewards": sum(p.reward_class == "partial_reward" for p in probes),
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


def _spread(items: Sequence, rng: random.Random) -> Iterator:
    """Visit every item once, in a random order whose every prefix is spread out.

    Cut the sequence into 1, 2, 4, ... equal strata. At each level, draw one
    random item from each stratum that has none yet.
    """
    n, strata, seen = len(items), 1, set()
    while len(seen) < n:
        strata = min(strata, n)
        used = {i * strata // n for i in seen}
        empty = [k for k in range(strata) if k not in used]
        rng.shuffle(empty)
        for k in empty:
            i = rng.randrange(-(-k * n // strata), -(-(k + 1) * n // strata))
            seen.add(i)
            yield items[i]
        strata *= 2


def _sample(items: Iterable, changed: Callable, rng: random.Random) -> Iterator:
    """Alternate between untouched items and those the solution changed.

    One changed row among thousands would otherwise rarely be drawn.
    """
    groups: tuple[list, list] = ([], [])
    for item in items:
        groups[bool(changed(item))].append(item)
    yield from _round_robin(_spread(group, rng) for group in groups)


def _round_robin(sources: Iterable[Iterator]) -> Iterator:
    """Take one from each source in turn. Open each source only when reached."""
    missing = object()
    pending = deque()
    for source in sources:
        if (first := next(source, missing)) is not missing:
            yield first
            pending.append(source)
    while pending:
        source = pending.popleft()
        if (following := next(source, missing)) is not missing:
            yield following
            pending.append(source)


def _csv_rows(text: Any) -> list[list[str]]:
    try:
        return list(csv.reader(io.StringIO(text, newline="")))
    except (csv.Error, TypeError):
        return []


def _csv_edits(before: Any, text: str, rng: random.Random) -> Edits:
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
    yield Edit("csv/header", render([[_changed(header[0]), *header[1:]], *body]))
    if swapped := _swap(body):
        yield Edit("csv/order", render([header, *swapped]), True)

    old = _csv_rows(before)
    order = list(
        _sample(range(1, len(rows)), lambda i: rows[i : i + 1] != old[i : i + 1], rng)
    )
    # One cell from every row before a second cell from any row. Start each
    # row at a random column so that every column gets tested too.
    starts = {i: rng.randrange(len(rows[i]) or 1) for i in order}
    for turn in range(max(map(len, body), default=0)):
        for i in order:
            if turn < len(rows[i]):
                j = (starts[i] + turn) % len(rows[i])
                data = rows.copy()
                data[i] = rows[i].copy()
                data[i][j] = _changed(rows[i][j])
                yield Edit(f"csv/cell/{i}/{j}", render(data))


def _xml_edits(data: str | bytes, rng: random.Random) -> Edits:
    """Keep namespace prefixes, including those used inside ODF formulas.

    The sources below share one document, so each must undo its edit before
    it yields.
    """
    with minidom.parseString(data) as doc:
        nodes = list(enumerate(doc.getElementsByTagName("*")))

        def metadata() -> Edits:
            for i, node in nodes:
                if node.localName in {"metadata", "meta"} and node.parentNode != doc:
                    parent, following = node.parentNode, node.nextSibling
                    parent.removeChild(node)
                    xml = doc.toxml()
                    parent.insertBefore(node, following)
                    yield Edit(f"xml/drop_metadata/{i}", xml)

        def order() -> Edits:
            for i, node in nodes:
                children = [c for c in node.childNodes if c.nodeType == c.ELEMENT_NODE]
                for a, b in zip(children, children[1:]):
                    if a.tagName == b.tagName and a.toxml() != b.toxml():
                        following = b.nextSibling
                        node.insertBefore(b, a)
                        xml = doc.toxml()
                        node.insertBefore(b, following)
                        yield Edit(f"xml/order/{i}", xml, True)
                        break

        def text() -> Edits:
            found = [
                (i, j, child)
                for i, node in nodes
                for j, child in enumerate(node.childNodes)
                if child.nodeType == child.TEXT_NODE and child.data.strip()
            ]
            for i, j, child in _spread(found, rng):
                # The text in a spreadsheet number cell only displays
                # office:value. Change both, or the cell still holds the
                # right number. A formula cell is recalculated on open.
                cell = child.parentNode
                while cell is not doc and not cell.hasAttribute("office:value"):
                    cell = cell.parentNode
                if cell is not doc and cell.hasAttribute("table:formula"):
                    continue
                old = child.data
                child.data = _changed(old)
                if cell is not doc:
                    value = cell.getAttribute("office:value")
                    cell.setAttribute("office:value", _changed(value))
                xml = doc.toxml()
                child.data = old
                if cell is not doc:
                    cell.setAttribute("office:value", value)
                yield Edit(f"xml/text/{i}/{j}", xml)

        def attributes() -> Edits:
            found = [
                (i, node, name, old)
                for i, node in nodes
                for name, old in node.attributes.items()
                if name != "xmlns" and not name.startswith("xmlns:")
            ]
            for i, node, name, old in _spread(found, rng):
                node.setAttribute(name, _changed(old))
                xml = doc.toxml()
                node.setAttribute(name, old)
                yield Edit(f"xml/attribute/{i}/{name}", xml)

        yield from metadata()
        # A table offers one swap per row. Try one, then leave the budget to
        # edits that are known to be wrong.
        swaps = order()
        yield from islice(swaps, 1)
        yield from text()
        yield from attributes()
        yield from swaps


def _odf_edits(data: bytes, rng: random.Random) -> Edits:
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
            yield Edit("odf/drop_metadata", pack("meta.xml", None))
        for edit in _xml_edits(source.read("content.xml"), rng):
            data = pack("content.xml", edit.state.encode("utf-8"))
            yield edit._replace(name=f"odf/{edit.name}", state=data)


def _edits(
    before: Any, value: Any, rng: random.Random, key: str = "", turn: int = 0
) -> Edits:
    """Make one edit at a time. turn picks which field of a row goes first."""
    if isinstance(value, dict):
        previous = before if isinstance(before, dict) else {}

        def field_edits(field: Any, child_turn: int) -> Edits:
            metadata = str(field).strip("_").lower() in {"meta", "metadata"}
            # A newly produced artifact must exist. Its internal representation
            # (e.g. the digest of a fresh export) need not be deterministic.
            added = isinstance(before, dict) and field not in before
            if metadata or added:
                edited = value.copy()
                del edited[field]
                kind = "drop_metadata" if metadata else "missing"
                yield Edit(f"{kind}/{field}", edited)
            if not added or not isinstance(value[field], dict):
                for edit in _edits(
                    previous.get(field), value[field], rng, str(field), child_turn
                ):
                    yield edit._replace(
                        name=f"{field}/{edit.name}", state={**value, field: edit.state}
                    )

        if not value:
            yield Edit("extra_field", {"unexpected": True})
        order = _sample(value, lambda k: previous.get(k) != value[k], rng)
        yield from _take_turns(field_edits, order, len(value), rng, turn)
    elif isinstance(value, list):
        previous = before if isinstance(before, list) else []

        def item_edits(i: int, child_turn: int) -> Edits:
            if i < 0:
                yield Edit("order", swapped, True)
                return
            old = previous[i] if i < len(previous) else None
            for edit in _edits(old, value[i], rng, turn=child_turn):
                edited = value.copy()
                edited[i] = edit.state
                yield edit._replace(name=f"{i}/{edit.name}", state=edited)

        if not value:
            yield Edit("extra_item", [1])
        order = _sample(
            range(len(value)), lambda i: value[i : i + 1] != previous[i : i + 1], rng
        )
        if swapped := _swap(value):
            order = chain([-1], order)
        yield from _take_turns(item_edits, order, len(value), rng, turn)
    elif isinstance(value, bytes) and value.startswith(b"PK\x03\x04"):
        yield from _odf_edits(value, rng)
    elif isinstance(value, bytes):
        encoding = "utf-8-sig" if value.startswith(b"\xef\xbb\xbf") else "utf-8"
        try:
            text = value.decode(encoding)
        except UnicodeDecodeError:
            yield Edit("bytes", _changed(value))
            return
        old = (
            before.decode("utf-8-sig", errors="replace")
            if isinstance(before, bytes)
            else None
        )
        for edit in _edits(old, text, rng, key, turn):
            yield edit._replace(state=edit.state.encode(encoding))
    elif isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            parsed = json.loads(value)
        except ValueError:
            yield Edit("text", _changed(value))
            return
        try:
            old = json.loads(before) if isinstance(before, str) else None
        except ValueError:
            old = None
        for edit in _edits(old, parsed, rng, turn=turn):
            data = json.dumps(edit.state, ensure_ascii=False)
            yield edit._replace(name=f"json/{edit.name}", state=data)
    elif isinstance(value, str) and value.lstrip().startswith("<"):
        try:
            yield from _xml_edits(value, rng)
        except ExpatError:
            yield Edit("text", _changed(value))
    elif isinstance(value, str) and (
        key.lower().endswith("csv") or ("," in value and "\n" in value)
    ):
        yield from _csv_edits(before, value, rng)
    else:
        yield Edit("untouched" if before == value else "target", _changed(value))
        if not key and isinstance(value, str):
            yield Edit("replacement", value + "?")


def _take_turns(
    edits: Callable[[Any, int], Edits],
    order: Iterable,
    size: int,
    rng: random.Random,
    turn: int,
) -> Edits:
    """Take one edit from each child in turn.

    A large array in one file should not consume the entire budget before we
    reach the other files. In a longer table there may only be budget for one
    edit per row, so start each row at a random field.
    """
    order = list(order)
    if order:
        turn %= len(order)
        order = order[turn:] + order[:turn]
    yield from _round_robin(
        edits(child, rng.randrange(1 << 30) if size > 4 else 0) for child in order
    )


def _mutations(before: Any, after: Any, *, limit: int, seed: int | None) -> Edits:
    if limit < 1 or before == after:
        raise ValueError("Need a changed reference state and a positive mutation limit")
    yield Edit("no_op", before)
    count = labeled = 0
    for edit in _edits(before, after, random.Random(seed or 0)):
        if edit.state == before or edit.state == after:
            continue
        # Swaps cannot fail a verifier. Save most of the budget for edits
        # that can.
        if edit.unlabeled and count - labeled >= max(1, limit // 8):
            continue
        yield edit
        count += 1
        labeled += not edit.unlabeled
        if count == limit:
            break
    if labeled < 2 and isinstance(after, dict):
        key = "unexpected"
        while key in after or (isinstance(before, dict) and key in before):
            key += "_"
        yield Edit("extra_field", {**after, key: True})
    elif not labeled:
        yield Edit("empty", after[:0] if isinstance(after, (str, bytes)) else None)


def mutations(
    before: Any, after: Any, *, limit: int = 64, seed: int | None = None
) -> Iterator[tuple[str, Any]]:
    """Yield the no-op and up to limit perturbations of the reference.

    The same seed gives the same edits. None means 0.
    """
    for edit in _mutations(before, after, limit=limit, seed=seed):
        yield edit.name, edit.state


def classify_reward(reward: float) -> str:
    """Name a reward by Harbor's threshold: only 1 or more is a pass."""
    if type(reward) not in (float, int) or not math.isfinite(reward):
        raise ValueError("Invalid reward")
    if reward >= 1:
        return "full_reward"
    return "partial_reward" if reward > 0 else "no_reward"


def _accepted(result: Any, *, expected: bool) -> tuple[bool, str | None]:
    """Return whether the verifier passed this state, and its reward class."""
    if type(result) is bool:
        return result, "full_reward" if result else "no_reward"
    if not isinstance(result, tuple) or len(result) != 2:
        raise ValueError("Verifier must return bool or (outcome, reward)")
    outcome, reward = result
    if not isinstance(outcome, str) or not outcome:
        raise ValueError("Invalid outcome")
    if outcome == "transport_error":
        raise ConnectionError("The verifier reported a transport error")
    reward_class = None if reward is None else classify_reward(reward)
    # The label and the reward can contradict each other. A reference needs
    # both. For any other state, either one is enough to count as accepted.
    signals = (outcome == "verified", reward_class == "full_reward")
    return (all(signals) if expected else any(signals)), reward_class


def audit_trial(
    verifier: Verifier,
    before: Any,
    after: Any,
    goal: Any = None,
    *,
    seed: int | None = None,
    limit: int = 64,
    extra_cases: Iterable[Edit | tuple[str, Any]] = (),
) -> Trial:
    """Check a reference state and independent counterexamples.

    seed also fixes which rows of a large state are sampled.
    """
    probes = []
    errors = 0

    def check(name: str, state: Any, expected: bool | None) -> None:
        nonlocal errors
        label = UNLABELED if expected is None else "labeled"
        try:
            result = verifier(deepcopy(before), deepcopy(state), deepcopy(goal))
            accepted, reward_class = _accepted(result, expected=expected is True)
            probes.append(Probe(name, expected, accepted, None, label, reward_class))
        except Exception as exc:
            # A crash is never evidence that a bad state was rejected.
            errors += int(isinstance(exc, (OSError, subprocess.SubprocessError)))
            probes.append(Probe(name, expected, None, type(exc).__name__, label))

    check("reference", after, True)
    if not errors:
        edits = _mutations(before, after, limit=limit, seed=seed)
        for edit in chain(edits, (Edit(*case) for case in extra_cases)):
            check(edit.name, edit.state, None if edit.unlabeled else False)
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


def _file_cases(target, seed: int | None = None) -> Edits:
    """Exercise the reader too, but only inside the fixture's temp directory."""
    sandbox = getattr(target, "sandbox", None)
    if not isinstance(sandbox, TemporaryDirectory):
        return
    root = Path(sandbox.name)
    rng = random.Random(seed or 0)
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
            for edit in islice(_edits(None, original, rng, path.name), 8):
                path.write_bytes(edit.state)
                state = target.read()
                # The Commons environment doesn't invoke the verifier on
                # unreadable files. Never count that as a verifier rejection.
                if state is not None:
                    name = f"file/{path.relative_to(root)}/{edit.name}"
                    yield edit._replace(name=name, state=state)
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
                with closing(_file_cases(target, seed)) as cases:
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
    seed: int | None = None,
) -> dict[str, Any]:
    """Run a Harbor solution and probe a single output in a prepared sandbox.

    Run in a fresh, disposable environment with the task's dependencies.
    The scripts run from workspace. Tests may use /logs/verifier or the
    VERIFIER_LOG_DIR environment variable. Of the caller's own variables they
    get only PATH, HOME and TMPDIR, so no API keys. They can still read files
    under HOME. Restore the solved file afterward.
    seed picks the sample of a large output. It is not passed to the task.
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

    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR") if k in os.environ}
    env["VERIFIER_LOG_DIR"] = str(logs)

    def run(script: str) -> None:
        subprocess.run(
            ["bash", str(root / script)],
            cwd=work,
            env=env,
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
            if not isinstance(metrics, dict):
                reward = metrics
            elif "reward" in metrics:
                reward = metrics["reward"]
            elif len(metrics) == 1:
                (reward,) = metrics.values()
            else:
                raise ValueError("Expected one Harbor reward")
        else:
            reward = float(score.read_text(encoding="utf-8"))
        passed = classify_reward(reward) == "full_reward"
        return ("verified" if passed else "failed", reward)

    try:
        before = path.read_bytes() if path.exists() else None
        run("solution/solve.sh")
        after = path.read_bytes()
        saved = {p: p.read_bytes() for p in (scores, score) if p.exists()}
        try:
            trial = audit_trial(verify, before, after, seed=seed)
        finally:
            path.write_bytes(after)
            for reward in (scores, score):
                reward.unlink(missing_ok=True)
                if reward in saved:
                    reward.write_bytes(saved[reward])
    except (OSError, subprocess.SubprocessError) as exc:
        trial = Trial(None, seed, transport_errors=1, error=str(exc))
    return eval_run([trial], task_id=root.name, execution_backend="harbor")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--seed",
        action="append",
        type=int,
        help="Repeat for multiple Track 1A trials. For Harbor, one sampling seed",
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
                if args.seed and len(args.seed) > 1:
                    parser.error("Harbor takes one --seed per run")
                report = audit_harbor(
                    args.directory,
                    workspace=args.workspace,
                    output=args.output,
                    reward_dir=args.reward_dir,
                    seed=args.seed[0] if args.seed else None,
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
    if report["review_required"]:
        print(
            f"Review required: {len(report['unlabeled_challenges'])} order swaps. "
            "Decide whether order matters for this task.",
            file=sys.stderr,
        )
    return {"accepted": 0, "rejected": 1}.get(report["audit_verdict"], 2)


if __name__ == "__main__":
    sys.exit(main())
