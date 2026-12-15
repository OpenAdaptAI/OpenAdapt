"""A draft task file from what OpenAdapt's recorder observed in one run.

The draft is built from the trace only: where the run started, the origins
the tab reached, the text the recorder typed, the heading on screen when the
save was held, and the fields of the reopened record that changed. Nothing
the agent said is read: not its messages, its ``finish`` summary, its tool
arguments as it sent them, or its error text. The agent being checked can't
write what it is checked against.

A draft is always ``status: draft``. It runs attended only, is refused by
``openadapt wrap run`` and by admission, and has no ``canary_params``: a
person supplies test values and pins it (``openadapt wrap pin``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from openadapt_flow.integrations.agents.recording import DRAFT, SCREEN_VERIFIER

__all__ = ["Trace", "build_draft", "draft_path", "write_draft"]

_SCHEMA = "openadapt.wrap-task/v1"
#: The longest observed text a draft keeps as one value.
_MAX_TEXT = 200


@dataclass(frozen=True)
class Trace:
    """What the recorder observed. Every field comes from OpenAdapt's own
    browser session, never from the agent's text."""

    #: The URL the run opened.
    started_url: str
    #: Every origin a page of the tab loaded from, in order.
    origins: tuple[str, ...] = ()
    #: Each text the recorder typed into the page, in order.
    typed: tuple[str, ...] = ()
    #: The first heading on screen when the save was held, if one was read.
    heading: Optional[str] = None
    #: Named fields of the reopened record whose value changed with the save.
    field_deltas: Mapping[str, str] = field(default_factory=dict)


def _origin(url: str) -> Optional[str]:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}"


def _one_line(text: str) -> str:
    return " ".join(str(text).split())[:_MAX_TEXT]


def build_draft(
    trace: Trace,
    *,
    instruction: str,
    params: Mapping[str, str],
    on_screen: Sequence[str] = (),
    expect_declared: Optional[Mapping[str, str]] = None,
    policy: Optional[str] = None,
    secret: Sequence[str] = (),
) -> dict[str, Any]:
    """The draft task for one observed run.

    ``instruction``, ``params`` (this run's inputs by name), ``on_screen``,
    ``expect_declared`` and ``policy`` are what the person who started the run
    declared on the command line; a declared field wins over an
    observed one. ``secret`` names the inputs that are sign-in values: no
    value of theirs is written. Everything else is read from ``trace``.
    """

    values = {str(v) for v in params.values() if str(v)}
    hidden = {_one_line(v) for name, v in params.items() if name in set(secret)}
    home = _origin(trace.started_url)
    origins = [
        origin
        for origin in dict.fromkeys(_origin(o) or "" for o in trace.origins)
        if origin and origin != home
    ]
    typed = [_one_line(text) for text in trace.typed]
    constants = [
        text
        for text in dict.fromkeys(typed)
        if text and text not in values and text not in hidden
    ]
    # A declared identity wins. Otherwise the observed heading is offered,
    # for the person to correct before pinning.
    identity = [_one_line(s) for s in on_screen if _one_line(s)]
    if not identity and trace.heading and _one_line(trace.heading):
        identity = [_one_line(trace.heading)]
    expect = {
        _one_line(name): _one_line(value)
        for name, value in trace.field_deltas.items()
        # A field that holds a typed value is an input, not a shared field.
        if _one_line(name) and _one_line(value) and _one_line(value) not in values
    }
    expect.update({str(k): str(v) for k, v in (expect_declared or {}).items()})
    task: dict[str, Any] = {
        "schema": _SCHEMA,
        "status": DRAFT,
        "instruction": instruction,
        "parameters": list(params),
        "url": trace.started_url,
        "on_screen": identity,
        "expect": expect,
        "verifier": dict(SCREEN_VERIFIER),
        "canary_params": [],
    }
    if origins:
        task["allow_origins"] = origins
    if constants:
        task["constants"] = constants
    if policy:
        task["policy"] = policy
    return task


def draft_path(instruction: str, root: str | Path = ".openadapt/tasks") -> Path:
    """``<root>/<slug>.draft.yaml`` for this instruction."""

    words = re.sub(r"\{[^}]*\}", " ", instruction.lower())
    slug = "-".join(re.findall(r"[a-z0-9]+", words)[:6])[:48].strip("-")
    return Path(root) / f"{slug or 'task'}.draft.yaml"


def write_draft(task: Mapping[str, Any], path: Path, *, force: bool = True) -> Path:
    """Write the draft. A draft replaces an earlier draft of the same name."""

    from openadapt_flow.wrap.taskfile import render, write_new

    if task.get("status") != DRAFT or task.get("canary_params"):
        raise ValueError("a generated task file is a draft with no canary values")
    text = render(
        task,
        path.suffix,
        header=(
            "Draft written by OpenAdapt from one watched run. Read it, correct it, add",
            "safe test values to canary_params, then accept it:",
            f'  openadapt wrap pin {path} --person "Your Name"',
        ),
    )
    write_new(path, text, force=force)
    return path
