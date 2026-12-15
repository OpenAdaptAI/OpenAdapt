"""Write wrap task files: ``openadapt wrap init`` and ``openadapt wrap pin``.

A task file is a decision someone made about a task: where it may go, which
record it is for, what it types and what a save must show. The agent being
checked never writes one. ``init`` writes a starter a person fills in. A
first run can write a draft from what OpenAdapt's recorder observed
(:mod:`openadapt_flow.wrap.draft`). ``pin`` is a person, at a terminal,
accepting a draft: it writes the file with ``status: pinned`` and the
SHA-256 of those bytes beside it. Every later load compares the two
(``TASK_CHANGED``), so an edit after pinning is refused until someone pins
again. Commit both files, so a change to the contract is a code review.
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import hashlib
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Optional

from openadapt_flow.integrations.agents.recording import (
    _MAX_TASK_BYTES,
    DRAFT,
    PINNED,
    SCREEN_VERIFIER,
    TaskSetupError,
    parse_task,
    read_task,
    sidecar_path,
)

__all__ = [
    "init_main",
    "interactive",
    "pin_main",
    "pinned_path",
    "render",
    "starter",
    "write_new",
]

_SCHEMA = "openadapt.wrap-task/v1"
_YAML = (".yaml", ".yml")
#: The order keys are written in, so a file reads top to bottom as a task.
_ORDER = (
    "schema",
    "status",
    "pinned_by",
    "pinned_at",
    "task_id",
    "instruction",
    "parameters",
    "url",
    "allow_origins",
    "on_screen",
    "constants",
    "expect",
    "verifier",
    "canary_params",
    "policy",
    "environment",
    "headless",
    "unique_canaries",
    "cache_dir",
)
_NOTES = {
    "status": "draft: attended runs only. `openadapt wrap pin` makes it pinned.",
    "instruction": "What to do. Each {name} is one of `parameters`.",
    "parameters": "The inputs that change from run to run.",
    "url": "Where the app opens. The run may reach only this origin.",
    "allow_origins": "Other origins the tab may reach.",
    "on_screen": "Text that must be on screen before a save: the right record.",
    "constants": "Other text the task may type that is not an input.",
    "expect": "Fields every record this task saves must show after the save.",
    "verifier": "How a save is checked. ui_readback reopens the record in the "
    "app, as a person would. A rest, sql or fhir read allows unattended runs.",
    "canary_params": "Inputs for one test save, made before a program is "
    "admitted. A real save: use safe test values.",
}


def interactive() -> bool:
    """True when a person can answer at this terminal.

    A typed answer is the evidence that a person approved a save, admitted a
    program or pinned a task, so piped input never counts.
    """

    return sys.stdin.isatty() and sys.stderr.isatty()


def _ordered(task: Mapping[str, Any]) -> dict[str, Any]:
    known = {name: task[name] for name in _ORDER if name in task}
    return {**known, **{k: v for k, v in task.items() if k not in known}}


def render(task: Mapping[str, Any], suffix: str, *, header: Sequence[str] = ()) -> str:
    """The task as file text: YAML with a note above each key, or JSON."""

    ordered = _ordered(task)
    if suffix.lower() not in _YAML:
        return json.dumps(ordered, indent=2, ensure_ascii=False) + "\n"
    import yaml

    lines = [f"# {line}".rstrip() for line in header]
    for name, value in ordered.items():
        if name in _NOTES:
            lines.append(f"# {_NOTES[name]}")
        # One key at a time, always through the safe dumper: text observed
        # on a page is written as a quoted scalar and can never add a key.
        lines.append(
            yaml.safe_dump(
                {name: value},
                sort_keys=False,
                allow_unicode=True,
                default_flow_style=False,
                width=10_000,
            ).rstrip("\n")
        )
    return "\n".join(lines) + "\n"


def _write(path: Path, text: str, *, exclusive: bool) -> None:
    """Write ``text`` whole or not at all; ``exclusive`` never replaces a file."""

    path.parent.mkdir(parents=True, exist_ok=True)
    handle, staged = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if exclusive:
            # A hard link fails when the name exists; a rename would replace.
            os.link(staged, path)
        else:
            os.replace(staged, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(staged)


def write_new(path: Path, text: str, *, force: bool = False) -> None:
    """Write a new task file; refuse an existing one unless ``force``."""

    try:
        _write(path, text, exclusive=not force)
    except FileExistsError:
        raise TaskSetupError("TASK_FILE_EXISTS") from None


# -- init ----------------------------------------------------------------------


def starter(instruction: Optional[str], url: Optional[str]) -> dict[str, Any]:
    """A starter task: every key present, the unknown ones marked TODO."""

    from openadapt_flow.compile_agent.pipeline import _PLACEHOLDER_RE

    text = instruction or "TODO: say what to do, for example Submit invoice {invoice}"
    return {
        "schema": _SCHEMA,
        "status": DRAFT,
        "instruction": text,
        "parameters": list(dict.fromkeys(_PLACEHOLDER_RE.findall(text))),
        "url": url or "https://your-app.example/",
        "on_screen": ["TODO: text that identifies the right record on screen"],
        "expect": {},
        "verifier": dict(SCREEN_VERIFIER),
        "canary_params": [],
    }


def init_main(rows: Sequence[str]) -> int:
    """``openadapt wrap init [INSTRUCTION] [--url URL] [--out PATH]``."""

    parser = argparse.ArgumentParser(
        prog="openadapt wrap init",
        allow_abbrev=False,
        description=(
            "Write a starter task file to read and fill in. It is a draft: "
            "run it attended with openadapt wrap --task FILE -- COMMAND, then "
            "accept it with openadapt wrap pin FILE."
        ),
    )
    parser.add_argument("instruction", nargs="?", help="What the task does")
    parser.add_argument("--url", help="Where the app opens")
    parser.add_argument(
        "--out",
        default="task.yaml",
        help="File to write: .yaml, .yml or .json (default task.yaml)",
    )
    parser.add_argument("--force", action="store_true", help="Replace an existing file")
    args = parser.parse_args(list(rows))
    out = Path(args.out).expanduser()
    if out.suffix.lower() not in (*_YAML, ".json"):
        parser.error("--out must end in .yaml, .yml or .json")
    task = starter(args.instruction, args.url)
    text = render(
        task,
        out.suffix,
        header=(
            "An OpenAdapt wrap task. Replace each TODO, then run it once:",
            f"  openadapt wrap --task {out} -- COMMAND",
            "The agent being checked never writes or edits this file.",
        ),
    )
    # The starter must load: a file init wrote is never the reason a run fails.
    parse_task(text.encode("utf-8"), out.suffix)
    try:
        write_new(out, text, force=args.force)
    except TaskSetupError:
        print(
            f"openadapt wrap init: {out} already exists; nothing was written. "
            "Pass --force to replace it, or --out PATH for another name "
            "[TASK_FILE_EXISTS]",
            file=sys.stderr,
        )
        return 2
    print(f"Wrote {out}", file=sys.stderr)
    print(
        f"Next: fill in each TODO, then: openadapt wrap --task {out} -- COMMAND",
        file=sys.stderr,
    )
    return 0


# -- pin -----------------------------------------------------------------------


def pinned_path(draft: Path) -> Path:
    """``name.draft.yaml`` pins to ``name.yaml``; any other name pins in place."""

    stem = draft.name.removesuffix(draft.suffix)
    if stem.endswith(".draft"):
        return draft.with_name(stem.removesuffix(".draft") + draft.suffix)
    return draft


def _summary(task: Mapping[str, Any]) -> list[str]:
    def listed(value: Any) -> str:
        return ", ".join(str(item) for item in value) if value else "(none)"

    expect = task.get("expect") or {}
    verifier = task.get("verifier") or {}
    return [
        f"  Task:          {task['instruction']}",
        f"  Inputs:        {listed(task['parameters'])}",
        f"  Opens:         {task['url']}",
        f"  May also reach: {listed(task.get('allow_origins'))}",
        f"  Right record:  {listed(task['on_screen'])}",
        f"  May also type: {listed(task.get('constants'))}",
        "  A save shows:  "
        + (", ".join(f"{k} = {v}" for k, v in expect.items()) or "(nothing set)"),
        f"  Checked by:    {verifier.get('kind', '?')}",
        f"  Test saves:    {len(task.get('canary_params') or [])}",
    ]


def _body(task: Mapping[str, Any]) -> list[str]:
    """The contract as text lines, without who pinned it or when."""

    contract = {
        k: v for k, v in task.items() if k not in ("status", "pinned_by", "pinned_at")
    }
    return render(contract, ".yaml").splitlines()


def _previous(target: Path) -> Optional[dict[str, Any]]:
    """The version pinned at ``target`` now, when its hash still matches."""

    try:
        document = read_task(target)
    except TaskSetupError:
        return None
    return document.task if document.status == PINNED else None


def _unpinned(path: Path) -> dict[str, Any]:
    """Read the file to pin. Its hash file, if any, is not checked here:
    pinning again is how an edited pinned file becomes loadable."""

    try:
        with path.open("rb") as incoming:
            data = incoming.read(_MAX_TASK_BYTES + 1)
    except (FileNotFoundError, NotADirectoryError):
        raise TaskSetupError("TASK_FILE_NOT_FOUND") from None
    except OSError:
        raise TaskSetupError("TASK_FILE_UNREADABLE") from None
    return parse_task(data, path.suffix)


def _record_fields(task: Mapping[str, Any]) -> None:
    """Refuse a record task whose fields the summary can't print.

    The loader checks the same types when the pinned file runs; here they
    are checked before a person is shown anything.
    """

    instruction, url = task.get("instruction"), task.get("url")
    if type(instruction) is not str or not instruction.strip():
        raise TaskSetupError("INVALID_TASK_PARAMETERS")
    if url is not None and type(url) is not str:
        raise TaskSetupError("INVALID_TASK_OPTIONS")
    names = task.get("parameters")
    if type(names) is not list or any(type(name) is not str for name in names):
        raise TaskSetupError("INVALID_TASK_STRINGS")
    for key in ("on_screen", "constants", "allow_origins"):
        value = task.get(key, [])
        if type(value) is not list or any(type(item) is not str for item in value):
            raise TaskSetupError("INVALID_TASK_STRINGS")
    expect = task.get("expect")
    if type(expect) is not dict or any(
        type(k) is not str or not k or type(v) is not str for k, v in expect.items()
    ):
        raise TaskSetupError("INVALID_TASK_EXPECT")
    if type(task.get("verifier")) is not dict:
        raise TaskSetupError("INVALID_GENERATED_READ")
    canaries = task.get("canary_params")
    if not canaries and (canaries is None or type(canaries) is list):
        raise TaskSetupError("PIN_NEEDS_CANARY")
    if type(canaries) is not list or any(type(row) is not dict for row in canaries):
        raise TaskSetupError("INVALID_CANARY_PARAMETERS")


def pin_main(
    rows: Sequence[str],
    *,
    ask: Optional[Callable[[str], str]] = None,
    is_interactive: Callable[[], bool] = interactive,
) -> int:
    """``openadapt wrap pin DRAFT --person NAME``."""

    parser = argparse.ArgumentParser(
        prog="openadapt wrap pin",
        allow_abbrev=False,
        description=(
            "Accept a draft task file. Shows what the task may do and what "
            "changed since the last pinned version, asks once, then writes "
            "the pinned file and its SHA-256 beside it. A pinned file that "
            "is edited afterwards is refused until it is pinned again."
        ),
    )
    parser.add_argument("draft", help="The draft task file")
    parser.add_argument(
        "--person", required=True, help="The person accepting it at this terminal"
    )
    parser.add_argument("--out", help="Pinned file to write (default: beside it)")
    args = parser.parse_args(list(rows))
    person = " ".join(args.person.split())
    if not person:
        parser.error("--person needs a name")
    if not is_interactive():
        # The typed answer is the evidence a person pinned it.
        parser.error(
            "pin requires an interactive terminal (a person types the "
            "confirmation); piped input is refused"
        )
    source = Path(args.draft).expanduser()
    target = Path(args.out).expanduser() if args.out else pinned_path(source)
    if target.suffix.lower() != source.suffix.lower():
        parser.error("--out must keep the draft's file type")
    out: Callable[[str], None] = lambda line: print(line, file=sys.stderr)  # noqa: E731
    try:
        task = _unpinned(source)
        from openadapt_flow.wrap.run0 import screen_task

        if task.get("verifier") == SCREEN_VERIFIER:
            # Every screen-task rule, before a person is asked anything.
            screen_task(task)
        else:
            _record_fields(task)
    except TaskSetupError as exc:
        from openadapt_flow.wrap.cli import task_error_line

        print(task_error_line("openadapt wrap pin", exc, str(source)), file=sys.stderr)
        return 2
    previous = _previous(target)
    out(f"Pin {source} as {target}:")
    for line in _summary(task):
        out(line)
    if previous is None:
        out("No pinned version yet: everything above is new.")
    else:
        changes = list(
            difflib.unified_diff(
                _body(previous), _body(task), "pinned", "this file", lineterm="", n=1
            )
        )
        out("Changes since the pinned version:" if changes else "No changes.")
        for line in changes:
            out("  " + line)
    question = f"Pin this task as {person}? [y/N] "
    if ask is None:
        from openadapt_flow.wrap.cli import _stderr_input

        ask = _stderr_input
    if ask(question).strip().lower() not in ("y", "yes"):
        out("Not pinned; nothing was written.")
        return 1
    pinned = dict(
        {k: v for k, v in task.items() if k not in ("pinned_by", "pinned_at")},
        status=PINNED,
        pinned_by=person,
        pinned_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )
    text = render(
        pinned,
        target.suffix,
        header=(
            "Pinned OpenAdapt wrap task. Editing this file makes it TASK_CHANGED until",
            "someone runs `openadapt wrap pin` again. Commit it with its .sha256 file.",
        ),
    )
    data = text.encode("utf-8")
    sidecar = sidecar_path(target)
    # The task first: a crash between the two writes leaves a file whose hash
    # does not match, which is refused, never one that loads unchecked.
    _write(target, text, exclusive=False)
    _write(
        sidecar,
        f"{hashlib.sha256(data).hexdigest()}  {target.name}\n",
        exclusive=False,
    )
    out(f"Pinned: {target}")
    out(f"Hash:   {sidecar}")
    out(f"Next: openadapt wrap --task {target} -- COMMAND")
    return 0
