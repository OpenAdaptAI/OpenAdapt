"""An attended run of a screen task: no task file needed, nothing admitted.

A screen task is checked the way a careful operator checks: every save is
held until a person at the terminal approves it, and after the save the
page is opened again in a second tab and read back. It needs no REST, SQL or
FHIR read of the app (its verifier is ``{"kind": "ui_readback"}``).

``openadapt wrap --url URL [--param NAME=VALUE ...] -- COMMAND`` builds one
in memory from flags; ``--task FILE`` runs one from a draft or pinned file.
Either way the run uses the same harness as every first run: the right-record
check before a save (:class:`~openadapt_flow.compile_agent.harness.SaveGate`),
the task's origins and typeable text
(:class:`~openadapt_flow.teach_scope.TeachGuard`), and OpenAdapt's recorder.

What this path can't do, by construction: it has no admitter, confirms no
checks, compiles nothing and never reports ``VERIFIED``. Its best result is
``READ_BACK``: the reopened page shows a change this run declared. That is
a value the recorder typed that is there now and was not shown before the
save, or a declared ``expect`` field that reads as declared now and read
otherwise before. Nothing typed may be missing and every ``expect`` field
must read as declared. A value that was already shown is not counted, and
an ``expect`` field the page does not expose leaves the result
``UNCHECKED``. A screen check is not a read of the system of record.
Unattended runs need a pinned task with a record read.

A sign-in value (an input sourced from ``OPENADAPT_FLOW_SECRET_<NAME>``) is
never shown at the approval prompt, used as the record's identity, looked
for on the reopened page or written to a draft. The recording withholds it
where every first run does: in a password field, or any field of a form
that has one. Every value typed into such a form is withheld, so none of
them can be read back.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from openadapt_flow.integrations.agents.recording import (
    DRAFT,
    SCREEN_VERIFIER,
    TaskSetupError,
)
from openadapt_flow.verdict import Errored, FailClosed, Observed, observe
from openadapt_flow.wrap.draft import Trace

__all__ = [
    "ScreenTask",
    "Session",
    "open_session",
    "prompt_from_command",
    "run_screen_task",
    "screen_task",
    "screen_task_from_flags",
]

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_DEFAULT_INSTRUCTION = "Complete the task in the application that is open"
#: A named form control's current value, by its name or id. Password, hidden
#: and file inputs are never read.
_FIELDS_JS = """() => {
  const out = {};
  for (const el of document.querySelectorAll('input, textarea, select')) {
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (['password', 'hidden', 'file', 'submit', 'button'].includes(type)) continue;
    const name = el.getAttribute('name') || el.id;
    if (!name || name in out) continue;
    out[name] = String(el.value ?? '');
  }
  return out;
}"""
_HEADING_JS = """() => {
  const el = document.querySelector('h1, h2, h3, [role="heading"]');
  return el ? (el.innerText || '') : null;
}"""


@dataclass(frozen=True)
class ScreenTask:
    """A task checked by reopening the screen. Attended only."""

    url: str
    instruction: str
    parameters: tuple[str, ...]
    on_screen: tuple[str, ...] = ()
    expect: Mapping[str, str] = field(default_factory=dict)
    constants: tuple[str, ...] = ()
    allow_origins: tuple[str, ...] = ()
    policy: Optional[str] = None
    headless: bool = True
    task_id: str = "screen-task"
    #: ``"draft"`` for a task built from flags or a draft file; ``"pinned"``
    #: for a pinned file; None for a hand-authored file.
    status: Optional[str] = DRAFT


def _texts(value: Any, code: str) -> tuple[str, ...]:
    if type(value) is not list or any(
        type(item) is not str or not item.strip() for item in value
    ):
        raise TaskSetupError(code)
    return tuple(value)


def screen_task(task: Mapping[str, Any]) -> ScreenTask:
    """Check a parsed screen task (:func:`~...recording.parse_task`) and build it.

    Unlike a task with a record read, ``parameters``, ``expect`` and
    ``canary_params`` may be empty: nothing is compiled or admitted from it.
    Every refusal is a fixed code with no value from the file.
    """

    from openadapt_flow.compile_agent.pipeline import _PLACEHOLDER_RE, check_target

    if task.get("verifier") != SCREEN_VERIFIER:
        raise TaskSetupError("INVALID_GENERATED_READ")
    instruction = task.get("instruction")
    parameters = task.get("parameters")
    if (
        type(instruction) is not str
        or not instruction.strip()
        or type(parameters) is not list
        or any(type(p) is not str or not _NAME.fullmatch(p) for p in parameters)
        or len(set(parameters)) != len(parameters)
        or set(parameters) & {"reset", "task_dir"}
        or not set(_PLACEHOLDER_RE.findall(instruction)) <= set(parameters)
    ):
        raise TaskSetupError("INVALID_TASK_PARAMETERS")
    expect = task.get("expect")
    if type(expect) is not dict or any(
        type(k) is not str or not k or type(v) is not str for k, v in expect.items()
    ):
        raise TaskSetupError("INVALID_TASK_EXPECT")
    canaries = task.get("canary_params")
    if type(canaries) is not list or any(
        type(row) is not dict
        or set(row) != set(parameters)
        or any(type(v) is not str for v in row.values())
        for row in canaries
    ):
        raise TaskSetupError("INVALID_CANARY_PARAMETERS")
    url = task.get("url")
    policy = task.get("policy")
    task_id = task.get("task_id", "screen-task")
    if (
        type(url) is not str
        or not url.strip()
        or (policy is not None and (type(policy) is not str or not policy.strip()))
        or type(task_id) is not str
        or not task_id.strip()
        or type(task.get("headless", True)) is not bool
    ):
        raise TaskSetupError("INVALID_TASK_OPTIONS")
    on_screen = _texts(task.get("on_screen"), "INVALID_TASK_STRINGS")
    constants = _texts(task.get("constants", []), "INVALID_TASK_STRINGS")
    origins = _texts(task.get("allow_origins", []), "INVALID_TASK_STRINGS")
    if any(text.lstrip().startswith("TODO") for text in (instruction, *on_screen)):
        # A starter file (``wrap init``) that nobody filled in.
        raise TaskSetupError("TASK_HAS_TODO")
    try:
        check_target(url)
    except ValueError:
        raise TaskSetupError("INVALID_TASK_OPTIONS") from None
    if policy is not None:
        from openadapt_flow.policy import builtin_policy_names

        # Recorded for the task file only: a screen run is governed by the
        # save gate and the task's scope, not by a policy's rules.
        if policy not in builtin_policy_names():
            raise TaskSetupError("UNKNOWN_POLICY")
    return ScreenTask(
        url=url,
        instruction=instruction,
        parameters=tuple(parameters),
        on_screen=on_screen,
        expect=dict(expect),
        constants=constants,
        allow_origins=origins,
        policy=policy,
        headless=task.get("headless", True),
        task_id=task_id,
        status=task.get("status"),
    )


def prompt_from_command(command: Sequence[str]) -> Optional[str]:
    """The prompt the caller wrote in the wrapped command, when it has one.

    That is its last argument, when it is a sentence and not an option or a
    path: ``claude -p "submit the invoice"``. This is the caller's own
    command line, never anything the agent said.
    """

    if len(command) < 2:
        return None
    last = command[-1].strip()
    if not last or last.startswith("-") or " " not in last:
        return None
    return last


def screen_task_from_flags(
    *,
    url: str,
    params: Sequence[str],
    instruction: Optional[str] = None,
    expect: Optional[Mapping[str, str]] = None,
    on_screen: Sequence[str] = (),
    policy: Optional[str] = None,
    command: Sequence[str] = (),
) -> ScreenTask:
    """The in-memory task for ``openadapt wrap --url URL -- COMMAND``.

    Always a draft. The instruction is ``instruction``, else the prompt in
    the wrapped command, else a general default.
    """

    text = instruction or prompt_from_command(command) or _DEFAULT_INSTRUCTION
    return screen_task(
        {
            "instruction": text,
            "parameters": list(params),
            "url": url,
            "verifier": dict(SCREEN_VERIFIER),
            "expect": dict(expect or {}),
            "on_screen": list(on_screen),
            "canary_params": [],
            "status": DRAFT,
            **({"policy": policy} if policy is not None else {}),
        }
    )


# -- the browser session -------------------------------------------------------


@dataclass
class Session:
    """OpenAdapt's own browser and recorder for one attended run."""

    page: Any
    computer: Any
    close: Callable[[], None]
    #: Called with the run's inputs before the agent acts: a password
    #: field, or the username field of a sign-in form, then takes its value
    #: as a secret the recording names and never holds.
    withhold: Callable[[Mapping[str, str]], None] = lambda inputs: None


def open_session(task: ScreenTask, guard: Any, work_dir: Path) -> Session:
    """Open the app under the task's scope and start the recorder."""

    from openadapt_flow.authoring import AuthoringSession
    from openadapt_flow.backends._owned import close_owned
    from openadapt_flow.backends.playwright_backend import PlaywrightBackend
    from openadapt_flow.jit.adapters import CaptureComputer
    from openadapt_flow.jit.compile_agent import AppNotOpened
    from openadapt_flow.secret_inputs import require_credential_observation

    try:
        backend, close_browser = PlaywrightBackend.launch(
            task.url,
            headless=task.headless,
            before_goto=guard.install,
            context_options=guard.context_options(),
        )
    except Exception as error:
        # No page of the app loaded, so nothing can have been saved.
        raise AppNotOpened(type(error).__name__) from error
    try:
        require_credential_observation(backend)
        session = AuthoringSession(
            backend, work_dir / "recording", backend_kind="web", app_url=task.url
        )
        computer = CaptureComputer(
            session, dialect="generic", page=backend.page, guard=guard
        )
        session.start_record()
    except BaseException as error:
        close_owned((close_browser,), primary=error)
        raise

    def stop_recorder() -> None:
        session.halt()

    def close() -> None:
        close_owned((stop_recorder, close_browser))

    return Session(
        page=backend.page,
        computer=computer,
        close=close,
        withhold=session.withhold_credentials,
    )


@dataclass(frozen=True)
class _PageRead:
    text: str
    fields: Mapping[str, str]


def _read_page(
    page: Any, url: str, allows_origin: Callable[[Optional[str]], bool]
) -> Optional[_PageRead]:
    """Open ``url`` in a second tab that can only read, and read it.

    Every request the tab starts other than GET, HEAD or OPTIONS is aborted,
    so the read can't save anything, and so is every one it starts to an
    origin the task did not declare. A request that may go is handed on to
    the browser context's own route (the scope guard) rather than sent from
    here. The browser follows a redirect without asking either route, so a
    redirect to another origin is still requested; None when the page ended
    on an undeclared origin, or can't be read: that page's text is never read.
    """

    def reads_only(route: Any) -> None:
        request = route.request
        if request.method not in ("GET", "HEAD", "OPTIONS") or not allows_origin(
            str(request.url)
        ):
            route.abort()
            return
        # ``fallback`` runs the next route (the guard); ``continue_`` would
        # send the request past it.
        (getattr(route, "fallback", None) or route.continue_)()

    def read() -> Optional[_PageRead]:
        tab = page.context.new_page()
        try:
            tab.route("**/*", reads_only)
            tab.goto(url, wait_until="load", timeout=15_000)
            if not allows_origin(str(getattr(tab, "url", ""))):
                return None
            fields = tab.evaluate(_FIELDS_JS)
            return _PageRead(
                text=str(tab.inner_text("body")),
                fields={str(k): str(v) for k, v in dict(fields).items()},
            )
        finally:
            # The read is already decided; a tab that won't close changes
            # nothing about it.
            observe(tab.close)

    # An unreadable page is "not checked".
    seen = observe(read)
    if isinstance(seen, Observed) and isinstance(seen.value, _PageRead):
        return seen.value
    return None


def _fold(text: str) -> str:
    return " ".join(str(text).split())


def _typed(log: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    """Each text the recorder typed, from its own action log."""

    out: list[str] = []
    for entry in log:
        native = entry.get("native")
        if not isinstance(native, Mapping) or native.get("kind") != "type":
            continue
        text = native.get("text")
        if isinstance(text, str) and text and text != "⟦withheld⟧":
            out.append(text)
    return tuple(out)


def run_screen_task(
    task: ScreenTask,
    values: Mapping[str, str],
    agent: Any,
    *,
    approve: Callable[[Any], bool],
    work_dir: Path,
    reopen_url: Optional[str] = None,
    secret: Sequence[str] = (),
    open_app: Callable[[ScreenTask, Any, Path], Session] = open_session,
) -> tuple[dict[str, Any], Optional[Trace]]:
    """Run ``agent`` on ``task`` once, attended; return the result and trace.

    ``approve`` is the person: it is called with each save's
    :class:`~openadapt_flow.compile_agent.harness.GateRequest` after the
    right-record check passed, and the save goes out only when it returns
    True. ``secret`` names the inputs that are sign-in values. The trace is
    None when no page of the app loaded.
    """

    from openadapt_flow.compile_agent.harness import Harness, SaveGate
    from openadapt_flow.jit.compile_agent import AppNotOpened, TaskRequest
    from openadapt_flow.privacy import task_bindings
    from openadapt_flow.teach_scope import TeachGuard, TeachScope

    if set(values) != set(task.parameters) or any(
        type(v) is not str for v in values.values()
    ):
        raise TaskSetupError("INVALID_TASK_PARAMETERS")
    public = {name: v for name, v in values.items() if name not in set(secret)}
    hidden = {_fold(v) for name, v in values.items() if name in set(secret)}
    # The right-record check needs text to look for. With none declared it
    # falls back to this run's own inputs, which only says the form holds
    # what was typed; the result says which of the two was checked.
    identity = task.on_screen or tuple(v for v in public.values() if v.strip())
    if not identity:
        raise TaskSetupError("ON_SCREEN_REQUIRED")
    record = dict(task.expect) or {
        f"on_screen_{i}": text for i, text in enumerate(identity, start=1)
    }
    scope = TeachScope.for_task(
        task.task_id,
        origins=[task.url, *task.allow_origins],
        record=record,
        inputs=dict(values),
        constants=[*identity, *task.constants],
    )
    guard = TeachGuard(scope)
    started = time.monotonic()
    result: dict[str, Any] = {
        "path": "agent",
        "mode": "attended",
        "task_status": task.status,
        "verified": False,
        "saves_approved": 0,
        "right_record": "declared" if task.on_screen else "inputs_only",
        "read_back": {"reopened": False, "checked": [], "missing": []},
        "model_calls": None,
        "usage_known": False,
        "agent_used": _agent_name(agent),
    }

    def done(status: str) -> dict[str, Any]:
        result["status"] = status
        result["seconds"] = round(time.monotonic() - started, 3)
        return result

    try:
        session = open_app(task, guard, work_dir)
    except AppNotOpened:
        return done("APP_UNREACHABLE"), None
    page = session.page
    origins: list[str] = []
    heading: list[str] = []
    held_text: list[str] = []

    def navigated(frame: Any) -> None:
        if getattr(frame, "parent_frame", None) is None:
            origins.append(str(getattr(frame, "url", "")))

    def hold(request: Any) -> bool:
        # What the page showed before the save, outside its form fields: a
        # value already there proves nothing when it is found afterwards.
        # With no baseline read, nothing is countable.
        shown = observe(lambda: str(page.inner_text("body")))
        held_text[:] = [str(shown.value)] if isinstance(shown, Observed) else []
        if not heading:
            # With no heading read, none is offered.
            seen = observe(lambda: page.evaluate(_HEADING_JS))
            if (
                isinstance(seen, Observed)
                and isinstance(seen.value, str)
                and seen.value.strip()
            ):
                heading.append(seen.value)
        return bool(approve(request))

    status = "NO_SAVE"
    before: Optional[_PageRead] = None
    after: Optional[_PageRead] = None
    typed: tuple[str, ...] = ()
    try:
        session.withhold(dict(values))
        page.on("framenavigated", navigated)
        try:
            where = reopen_url.format(**values) if reopen_url else None
        except (LookupError, ValueError):
            raise TaskSetupError("REOPEN_URL_OUT_OF_SCOPE") from None
        if where is not None:
            if not scope.allows_origin(where):
                raise TaskSetupError("REOPEN_URL_OUT_OF_SCOPE")
            before = _read_page(page, where, scope.allows_origin)
        harness = Harness(
            session.computer,
            SaveGate(identity, hold),
            keep=[*task.expect.values()],
            evidence_dir=work_dir / "gates",
            bindings=task_bindings(identity=identity, params=values),
        )
        request = TaskRequest(
            task_id=task.task_id,
            instruction=_render(task.instruction, values),
            inputs=dict(values),
        )

        def drive() -> None:
            agent.drive(request, harness)
            guard.finish()

        # Whatever stops the agent (a refused save, a scope violation, a
        # failed command, anything else) is kept by its type only, never its
        # text.
        try:
            drove = observe(drive)
        except FailClosed as error:
            drove = Errored(type(error).__name__, "")
        failure = drove.exc_type if isinstance(drove, Errored) else None
        decisions = [str(entry.get("decision")) for entry in harness.gate_log]
        approved = decisions.count("approved_by_hold")
        result["saves_approved"] = approved
        typed = tuple(
            text for text in _typed(session.computer.log) if _fold(text) not in hidden
        )
        if guard.violations or failure == "ScopeViolation":
            status = "SCOPE_REFUSED"
        elif "refused_wrong_record" in decisions:
            status = "REFUSED_WRONG_RECORD"
        elif "refused_by_hold" in decisions:
            status = "SAVE_NOT_APPROVED"
        elif failure == "CommandFailed":
            status = "COMMAND_FAILED"
        elif failure is not None:
            status = "STOPPED"
        elif approved:
            status = "UNCHECKED"
        if failure is not None:
            # The kind of stop only; its text can hold a value from the page.
            result["stopped_by"] = failure
        if approved:
            # A save went out, whatever happened after it: read the screen
            # back before saying anything about it.
            target = where or str(getattr(page, "url", ""))
            if target and scope.allows_origin(target):
                after = _read_page(page, target, scope.allows_origin)
            if after is not None:
                if where is not None:
                    # The record page as it was before the agent acted. If
                    # that read failed there is no baseline at all.
                    prior = _shown(before) if before is not None else None
                else:
                    prior = _fold(held_text[0]) if held_text else None
                read_back = _judge(
                    task, public, typed, prior, after, before if where else None
                )
                result["read_back"] = read_back
                if status == "UNCHECKED":
                    if read_back["expect_mismatch"]:
                        status = "READ_BACK_MISMATCH"
                    elif read_back["missing"]:
                        status = "READ_BACK_MISSING"
                    elif not read_back["expect_unread"] and (
                        read_back["checked"] or read_back["expect_changed"]
                    ):
                        status = "READ_BACK"
    finally:
        session.close()
    deltas: dict[str, str] = {}
    if before is not None and after is not None:
        deltas = {
            name: value
            for name, value in after.fields.items()
            if before.fields.get(name) != value and _fold(value) not in hidden
        }
    trace = Trace(
        started_url=task.url,
        origins=tuple(origins),
        typed=typed,
        heading=heading[0] if heading else None,
        field_deltas=deltas,
    )
    return done(status), trace


def _shown(read: _PageRead) -> str:
    return _fold(read.text + " " + " ".join(read.fields.values()))


def _judge(
    task: ScreenTask,
    public: Mapping[str, str],
    typed: Sequence[str],
    prior: Optional[str],
    after: _PageRead,
    before: Optional[_PageRead],
) -> dict[str, Any]:
    """Compare the reopened page with what was typed and what was declared.

    An input counts only when the recorder typed it and the page did not
    already show it before the save (``prior``; None means there was no
    baseline, so nothing counts). A declared ``expect`` field is compared
    only when the reopened page has a field of that name, and is evidence of
    this run's save (``expect_changed``) only when the same page, read
    before the agent acted (``before``), had that field with another value.
    """

    shown = _shown(after)
    sent = {_fold(text) for text in typed}
    was_typed = [n for n, v in public.items() if v and _fold(v) in sent]
    checked = [
        n for n in was_typed if prior is not None and _fold(public[n]) not in prior
    ]
    return {
        "reopened": True,
        "checked": checked,
        "missing": [n for n in checked if _fold(public[n]) not in shown],
        "already_shown": [n for n in was_typed if n not in checked],
        "expect_checked": [n for n in task.expect if n in after.fields],
        "expect_changed": [
            n
            for n, wanted in task.expect.items()
            if before is not None
            and n in before.fields
            and _fold(before.fields[n]) != _fold(wanted)
            and _fold(after.fields.get(n, "")) == _fold(wanted)
            and n in after.fields
        ],
        "expect_mismatch": [
            n
            for n, wanted in task.expect.items()
            if n in after.fields and _fold(after.fields[n]) != _fold(wanted)
        ],
        "expect_unread": [n for n in task.expect if n not in after.fields],
    }


def _render(instruction: str, values: Mapping[str, str]) -> str:
    from openadapt_flow.compile_agent.pipeline import _PLACEHOLDER_RE

    return _PLACEHOLDER_RE.sub(
        lambda match: values.get(match.group(1), match.group(0)), instruction
    )


def _agent_name(agent: Any) -> Optional[str]:
    command = getattr(agent, "command", None)
    if isinstance(command, (list, tuple)) and command and isinstance(command[0], str):
        return Path(command[0]).name
    return None


def run_dir() -> Path:
    """A new folder for one attended run's recording and gate evidence."""

    home = Path(os.environ.get("OPENADAPT_HOME") or "~/.openadapt").expanduser()
    return home / "wrap" / "run0" / time.strftime("%Y%m%dT%H%M%S")
