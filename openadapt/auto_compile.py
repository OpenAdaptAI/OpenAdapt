"""Run an agent once, then replay what it did with no agent and no YAML.

``auto_compile(agent, workflow_id=...)`` returns an ``AutoCompiler``. Its
``run(driver, params)`` does one of two things:

* **Run 1 (cold).** No program is cached for the workflow yet, so the agent
  does the task through a recording driver. Filling fields is never gated.
  The one save (``driver.submit(target)``, or a step action of type
  ``submit``) is held: ``on_before_commit(card)`` sees the staged values and
  may refuse, and then nothing is sent. After the save the screen is read
  back. When every typed value shows on it and no new error text appeared,
  the run is ``VERIFIED`` and the trace is compiled into a program: the steps
  with each typed value replaced by the parameter it came from, the post-save
  check to repeat, and the parameters that name the record. The program is a
  JSON file under ``cache_dir`` that carries its own SHA-256.
* **Run 2..N (warm).** The program is replayed with the new parameters. The
  agent is never called (``agent_calls == 0``).

Both runs claim ``(app, item key)`` in a work lease before touching the form
and send the save through ``BoundedSettleAndReconcile``, so two workers or a
retry cannot save the same record twice. The lease is ``lease=`` when given;
else a ``RemoteWorkLease`` when ``OPENADAPT_LEASE_URL`` is set (with
``OPENADAPT_API_KEY`` as its key), so workers on several machines share one;
else a ``SharedWorkLease`` SQLite file under ``cache_dir``. The lease carries the
idempotency: the settle step does not reopen the record before saving
(``check_before_submit=False``), because a post-save screen can't show a
record absent before it exists. After the save the settle step reads the
screen back until the check passes or its budget runs out.

Every run returns an ``AutoRunResult`` with one word:

* ``VERIFIED``: the save was sent once and the post-save check passed.
* ``DUPLICATE_SKIPPED``: the lease says this record was already saved, so
  nothing was done.
* ``STOPPED``: anything else. A step whose field is gone, parameters that
  don't match the program, a refused save card, or a post-save check that
  didn't pass all stop the run instead of guessing. A save that was sent but
  not confirmed leaves the lease held as uncertain, so a retry stops too until
  a person checks the record.

The result carries a ``WrapReceipt`` (the receipt ``openadapt.wrap`` writes),
signed with this computer's ``openadapt trust init`` key by default or with
``signing_key=``. ``verify_wrap_receipt(result.receipt, trusted_keys=[...])``
checks it offline.

What the post-save check reads is the visible screen text (``same_screen``).
When the driver also has ``reopen_text(params)``, the check runs on the
reopened record too and the receipt says ``reopened``. Values are matched as
whole words on case- and space-folded text; an empty value is never taken as
shown. Nothing here names an application.

``cloud_prepare_gate(base_url, api_key)`` builds an ``on_before_commit`` that
sends a zero-PHI copy of the staged card to a sign-off queue and waits for a
person to approve it. Rejected, unanswered or unreachable means no save.

This is the in-process path for a Python agent. The governed path, with
admission, canary runs and an MCP tool, is ``openadapt flow wrap``.
"""

from __future__ import annotations

import enum
import hashlib
import json
import os
import re
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from openadapt.transducer_concurrency import (
    BoundedSettleAndReconcile,
    ClaimDecision,
    LeaseClaim,
    LeaseUnavailable,
    ReadBack,
    RemoteWorkLease,
    SettleOutcome,
    SettleResult,
    SharedWorkLease,
    canonical_item_key,
)

__all__ = [
    "AutoCompiler",
    "AutoRunOutcome",
    "AutoRunResult",
    "CommitRejected",
    "CompiledProgram",
    "PlaywrightDriver",
    "ProgramStep",
    "StagedCard",
    "auto_compile",
    "cloud_prepare_gate",
    "zero_phi_prepare_card",
]

PROGRAM_SCHEMA = "openadapt.auto_compile.program/v1"

#: Words that mean a save went wrong on most screens. A word already visible
#: before Run 1's save (a field label, say) is dropped from the program's list.
DEFAULT_ERROR_MARKERS: tuple[str, ...] = (
    "error",
    "invalid",
    "failed",
    "required",
    "could not",
    "unable to",
    "not saved",
    "try again",
)

#: Parameter names that look like a record's own identifier.
_ID_SUFFIXES: tuple[str, ...] = ("_id", "_code", "_key", "_no", "_num", "_number")
_ID_NAMES: frozenset[str] = frozenset({"id", "key", "code", "number"})
_TERMINAL_ACTION_TYPES: frozenset[str] = frozenset(
    {"done", "answer", "infeasible", "finish", "terminate"}
)


class AutoRunOutcome(str, enum.Enum):
    """The one word an ``AutoRunResult`` carries."""

    @staticmethod
    def _generate_next_value_(
        name: str, start: int, count: int, last_values: list[Any]
    ) -> str:
        return name

    VERIFIED = enum.auto()
    STOPPED = enum.auto()
    DUPLICATE_SKIPPED = enum.auto()


class Driver(Protocol):
    """What the compiler needs from a page. ``goto`` and ``reopen_text`` are optional."""

    def fill(self, target: str, value: str) -> Any: ...

    def click(self, target: str) -> Any: ...

    def screen_text(self) -> str: ...


class PlaywrightDriver:
    """A ``Driver`` over a Playwright ``Page`` (sync API).

    ``timeout_ms`` is short on purpose: a selector that no longer matches
    should stop the run quickly, not wait half a minute.
    """

    def __init__(self, page: Any, *, timeout_ms: float = 5000) -> None:
        self.page = page
        self.timeout_ms = timeout_ms

    def goto(self, url: str) -> Any:
        return self.page.goto(url)

    def fill(self, target: str, value: str) -> Any:
        return self.page.fill(target, value, timeout=self.timeout_ms)

    def click(self, target: str) -> Any:
        return self.page.click(target, timeout=self.timeout_ms)

    def screen_text(self) -> str:
        return str(self.page.inner_text("body"))


class CommitRejected(Exception):
    """Raised inside Run 1 when the save may not be sent."""


@dataclass(frozen=True)
class StagedCard:
    """What ``on_before_commit`` sees before Run 1's save is sent."""

    workflow_id: str
    app: str
    item_key: str
    commit_target: str
    fields: Mapping[str, str]
    params: Mapping[str, Any]
    steps: tuple[ProgramStep, ...]


@dataclass(frozen=True)
class ProgramStep:
    """One replayable step. A ``fill`` takes its value from ``param`` when set."""

    op: str
    target: str
    value: str | None = None
    param: str | None = None
    check: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "op": self.op,
            "target": self.target,
            "value": self.value,
            "param": self.param,
            "check": self.check,
        }

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> ProgramStep:
        return cls(
            op=str(raw["op"]),
            target=str(raw["target"]),
            value=None if raw.get("value") is None else str(raw["value"]),
            param=None if raw.get("param") is None else str(raw["param"]),
            check=bool(raw.get("check", False)),
        )


@dataclass(frozen=True)
class CompiledProgram:
    """A workflow compiled from one verified Run 1."""

    workflow_id: str
    app: str
    steps: tuple[ProgramStep, ...]
    commit_target: str
    params: tuple[str, ...]
    item_key_fields: tuple[str, ...]
    error_markers: tuple[str, ...]
    check_reopened: bool
    source_trace_sha256: str

    def body(self) -> dict[str, Any]:
        return {
            "schema": PROGRAM_SCHEMA,
            "workflow_id": self.workflow_id,
            "app": self.app,
            "steps": [s.to_json() for s in self.steps],
            "commit_target": self.commit_target,
            "params": list(self.params),
            "item_key_fields": list(self.item_key_fields),
            "error_markers": list(self.error_markers),
            "check_reopened": self.check_reopened,
            "source_trace_sha256": self.source_trace_sha256,
        }

    @property
    def sha256(self) -> str:
        return _sha256(self.body())

    def to_json(self) -> dict[str, Any]:
        return {**self.body(), "sha256": self.sha256}

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> CompiledProgram:
        """Load a program; a wrong schema or a SHA-256 that doesn't match raises."""
        if raw.get("schema") != PROGRAM_SCHEMA:
            raise ValueError(f"not an auto-compile program: {raw.get('schema')!r}")
        program = cls(
            workflow_id=str(raw["workflow_id"]),
            app=str(raw["app"]),
            steps=tuple(ProgramStep.from_json(s) for s in raw["steps"]),
            commit_target=str(raw["commit_target"]),
            params=tuple(str(p) for p in raw["params"]),
            item_key_fields=tuple(str(p) for p in raw["item_key_fields"]),
            error_markers=tuple(str(m) for m in raw["error_markers"]),
            check_reopened=bool(raw["check_reopened"]),
            source_trace_sha256=str(raw["source_trace_sha256"]),
        )
        if program.sha256 != raw.get("sha256"):
            raise ValueError("program file was changed after it was compiled")
        return program

    def item_key(self, params: Mapping[str, Any]) -> str:
        return canonical_item_key(*(params[k] for k in self.item_key_fields))


@dataclass(frozen=True)
class AutoRunResult:
    """What one ``AutoCompiler.run`` did."""

    outcome: AutoRunOutcome
    mode: str
    workflow_id: str
    app: str
    item_key: str
    agent_calls: int
    submits: int
    reason: str
    receipt: Any
    compiled: bool = False
    program_path: Path | None = None
    program_sha256: str | None = None
    settle: SettleResult | None = None

    @property
    def verified(self) -> bool:
        return self.outcome is AutoRunOutcome.VERIFIED


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _sha256(payload: Any) -> str:
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _fold(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _shows(value: str, text: str) -> bool:
    """True when ``value`` appears in ``text`` as whole words."""
    needle = _fold(value)
    if not needle:
        return False
    return re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", _fold(text)) is not None


def _markers_in(text: str, markers: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(m for m in markers if _shows(m, text))


def _key_fields(
    params: Mapping[str, Any], key: tuple[str, ...] | None
) -> tuple[str, ...]:
    """The parameters that name the record: ``key`` when given, else the
    id-like ones, else all of them."""
    if key is not None:
        missing = [k for k in key if k not in params]
        if missing:
            raise KeyError(f"key fields not in params: {missing}")
        return tuple(key)
    idish = tuple(
        k
        for k in sorted(params)
        if k.casefold() in _ID_NAMES or k.casefold().endswith(_ID_SUFFIXES)
    )
    return idish or tuple(sorted(params))


def _action_field(action: Any, *names: str) -> Any:
    for name in names:
        value = (
            action.get(name)
            if isinstance(action, Mapping)
            else getattr(action, name, None)
        )
        if value is not None:
            return value
    return None


@dataclass
class _ScreenCheck:
    """The post-save check: these values on screen, none of these markers."""

    app: str
    run_id: str
    expected: Mapping[str, str]
    markers: tuple[str, ...]
    reopen: Callable[[], Any] | None
    passed: bool = False
    refuted: bool = False
    reason: str = "not run"

    @property
    def checked_how(self) -> str:
        return "reopened" if self.reopen is not None else "same_screen"

    def read(self, screen: Callable[[], Any]) -> ReadBack:
        """One read of the screen (and the reopened record), folded by the
        verdict kernel: PRESENT only when every obligation holds."""
        from openadapt_flow.verdict import (
            Missing,
            Obligations,
            Observed,
            Result,
            Status,
            Subject,
            observe,
            settle,
        )

        surfaces: list[tuple[str, Callable[[], Any]]] = [("post_save_screen", screen)]
        if self.reopen is not None:
            surfaces.append(("reopened", self.reopen))
        subjects: list[Any] = []
        results: list[Any] = []
        for surface, read in surfaces:
            obs = observe(read)
            if isinstance(obs, Observed) and not isinstance(obs.value, str):
                obs = Missing(f"{surface} read returned {type(obs.value).__name__}")

            def subject(name: str, surface: str = surface) -> Any:
                return Subject(
                    run_id=self.run_id, system=self.app, surface=surface, field=name
                )

            for name, value in self.expected.items():

                def judge(text: object, value: str = value) -> tuple[Any, str]:
                    if not _fold(value):
                        return Status.NOT_CHECKED, "an empty value can't be seen"
                    if _shows(value, str(text)):
                        return Status.HELD, "value shown"
                    return Status.REFUTED, "value not shown"

                subjects.append(subject(name))
                results.append(Result.from_observation(subject(name), obs, judge))

            def no_error(text: object) -> tuple[Any, str]:
                found = _markers_in(str(text), self.markers)
                if found:
                    return Status.REFUTED, "error text: " + ", ".join(found)
                return Status.HELD, "no error text"

            subjects.append(subject("error_text"))
            results.append(
                Result.from_observation(subject("error_text"), obs, no_error)
            )
        if not self.expected:
            # No typed value to look for: "no error text" alone proves nothing.
            nothing = Subject(run_id=self.run_id, system=self.app, field="typed_values")
            subjects.append(nothing)
            results.append(Result.not_checked(nothing, "no typed value to look for"))
        settled = settle(Obligations.fix(subjects, source="auto_compile"), results)
        self.passed = settled.passes
        self.refuted = bool(settled.refuted)
        problems = [
            f"{s.surface}:{s.field}" for s in (*settled.refuted, *settled.not_checked)
        ]
        self.reason = f"{len(settled.held)}/{settled.total} checks held" + (
            f"; failed: {', '.join(problems)}" if problems else ""
        )
        # A screen that refutes the check doesn't show the record is absent:
        # the save may have landed wrong. Only PRESENT or UNKNOWN, so the settle
        # step can never call a refuted save safe to retry.
        return ReadBack.PRESENT if self.passed else ReadBack.UNKNOWN


class _Recorder:
    """The driver an agent gets in Run 1: records every step, gates the save."""

    def __init__(self, driver: Any, on_submit: Callable[[str], None]) -> None:
        self._driver = driver
        self._on_submit = on_submit
        self.steps: list[ProgramStep] = []
        self.rejected = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._driver, name)

    def _closed(self) -> None:
        if self.rejected:
            raise CommitRejected("the save was refused; the run is over")

    def goto(self, url: str) -> Any:
        self._closed()
        out = self._driver.goto(url)
        self.steps.append(ProgramStep("goto", str(url)))
        return out

    def fill(self, target: str, value: str) -> Any:
        self._closed()
        out = self._driver.fill(target, value)
        self.steps.append(ProgramStep("fill", str(target), value=str(value)))
        return out

    def click(self, target: str) -> Any:
        self._closed()
        out = self._driver.click(target)
        self.steps.append(ProgramStep("click", str(target)))
        return out

    def submit(self, target: str) -> None:
        self._closed()
        self._on_submit(str(target))

    def screen_text(self) -> str:
        return self._driver.screen_text()


# ---------------------------------------------------------------------------
# the compiler
# ---------------------------------------------------------------------------


@dataclass
class AutoCompiler:
    """Run 1 with the agent, compile, then Run 2..N with no agent.

    ``agent`` is either a callable ``agent(driver, params)`` (a Playwright
    script, a Browser Use wrapper) or a step agent with
    ``act(observation, task, history)`` returning actions like
    ``{"type": "fill", "target": "#name", "value": "Ada"}``; types are
    ``goto``, ``fill``, ``click``, ``submit`` and ``done``. Each ``act`` call is
    one agent call; a plain callable counts as one.
    """

    agent: Any
    workflow_id: str
    app: str = "app"
    cache_dir: str | Path = Path(".openadapt") / "auto_compile"
    key: tuple[str, ...] | None = None
    on_before_commit: Callable[[StagedCard], bool] | None = None
    signing_key: Any = None
    error_markers: tuple[str, ...] = DEFAULT_ERROR_MARKERS
    max_agent_steps: int = 50
    lease: Any = None
    lease_ttl_s: float = 60.0
    lease_wait_s: float = 30.0
    lease_poll_s: float = 0.25
    settle_options: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.workflow_id.strip():
            raise ValueError("workflow_id must not be empty")
        self.cache_dir = Path(self.cache_dir).expanduser()

    # -- storage ------------------------------------------------------------
    @property
    def program_path(self) -> Path:
        name = hashlib.sha256(f"{self.app}\n{self.workflow_id}".encode()).hexdigest()
        return Path(self.cache_dir) / "programs" / f"{name[:32]}.json"

    def load_program(self) -> CompiledProgram | None:
        """The cached program, or None. A damaged or changed file raises."""
        path = self.program_path
        if not path.is_file():
            return None
        return CompiledProgram.from_json(json.loads(path.read_text("utf-8")))

    def _save_program(self, program: CompiledProgram) -> Path:
        path = self.program_path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(program.to_json(), fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        return path

    def _lease(self) -> Any:
        if self.lease is not None:
            return self.lease
        # One worker id per run: two runs in one process must not share a claim.
        url = os.environ.get("OPENADAPT_LEASE_URL", "").strip()
        if url:
            return RemoteWorkLease(
                url,
                api_key=os.environ.get("OPENADAPT_API_KEY") or None,
                worker_id=f"{os.getpid()}-{uuid.uuid4().hex[:12]}",
                ttl_s=self.lease_ttl_s,
            )
        return SharedWorkLease(
            Path(self.cache_dir) / "lease.sqlite3",
            worker_id=f"{os.getpid()}-{uuid.uuid4().hex[:12]}",
            ttl_s=self.lease_ttl_s,
        )

    def _settler(self, check: _ScreenCheck, driver: Any) -> BoundedSettleAndReconcile:
        options = {"initial_delay_s": 0.5, "max_polls": 4, "budget_s": 15.0}
        options.update(self.settle_options)
        return BoundedSettleAndReconcile(
            read_back=lambda: check.read(driver.screen_text),
            check_before_submit=False,
            **options,
        )

    # -- entry point --------------------------------------------------------
    def run(self, driver: Any, params: Mapping[str, Any]) -> AutoRunResult:
        """Run 2..N when a program is cached for this workflow, else Run 1."""
        try:
            import openadapt_flow.verdict  # noqa: F401
        except ImportError as exc:
            raise ImportError(
                "auto_compile checks saves with openadapt-flow's verdict kernel. "
                "Install with: pip install 'openadapt-flow>=4.1' (Python 3.11 or 3.12)"
            ) from exc
        params = dict(params)
        try:
            program = self.load_program()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key="",
                reason=f"cached program can't be used: {exc}",
                params=params,
            )
        if program is None:
            return self._cold(driver, params)
        return self._warm(driver, params, program)

    # -- lease --------------------------------------------------------------
    def _claim(self, lease: Any, item_key: str) -> LeaseClaim:
        claim = lease.claim(self.app, item_key)
        # Another worker holds the record, maybe with its save in flight. Wait
        # for it to end: a commit means skip, a release means ours to do. A
        # save left uncertain by a worker that died keeps it held until a
        # person resolves it, so the wait runs out and this run stops.
        if claim.decision in (ClaimDecision.WAIT, ClaimDecision.HELD_UNCERTAIN):
            lease.wait(
                self.app,
                item_key,
                timeout_s=self.lease_wait_s,
                poll_s=self.lease_poll_s,
            )
            claim = lease.claim(self.app, item_key)
        return claim

    def _no_lease(
        self, exc: Exception, mode: str, item_key: str, params: Mapping[str, Any]
    ) -> AutoRunResult:
        return self._result(
            AutoRunOutcome.STOPPED,
            mode,
            item_key=item_key,
            reason=f"the work lease could not be reached ({exc}); nothing was done",
            params=params,
        )

    def _not_granted(
        self, claim: LeaseClaim, mode: str, item_key: str, params: Mapping[str, Any]
    ) -> AutoRunResult:
        if claim.decision is ClaimDecision.SKIP_COMMITTED:
            return self._result(
                AutoRunOutcome.DUPLICATE_SKIPPED,
                mode,
                item_key=item_key,
                reason="this record was already saved; nothing was done",
                params=params,
            )
        holder = claim.record.holder if claim.record is not None else "?"
        return self._result(
            AutoRunOutcome.STOPPED,
            mode,
            item_key=item_key,
            reason=f"record is held by {holder} ({claim.decision.value}); nothing was done",
            params=params,
        )

    # -- Run 1 --------------------------------------------------------------
    def _cold(self, driver: Any, params: dict[str, Any]) -> AutoRunResult:
        from openadapt_flow.verdict import Errored, Observed, observe

        try:
            key_fields = _key_fields(params, self.key)
        except KeyError as exc:
            return self._result(
                AutoRunOutcome.STOPPED,
                "cold",
                item_key="",
                reason=str(exc),
                params=params,
            )
        item_key = canonical_item_key(*(params[k] for k in key_fields))
        lease = self._lease()
        try:
            claim = self._claim(lease, item_key)
        except LeaseUnavailable as exc:
            return self._no_lease(exc, "cold", item_key, params)
        if not claim.granted:
            return self._not_granted(claim, "cold", item_key, params)

        run_id = uuid.uuid4().hex
        state: dict[str, Any] = {}
        recorder: _Recorder

        def on_submit(target: str) -> None:
            if "settle" in state:
                recorder.rejected = True
                raise CommitRejected("a second save in one run is not compiled")
            fields = {s.target: s.value or "" for s in recorder.steps if s.op == "fill"}
            card = StagedCard(
                workflow_id=self.workflow_id,
                app=self.app,
                item_key=item_key,
                commit_target=target,
                fields=fields,
                params=dict(params),
                steps=tuple(recorder.steps),
            )
            hook = self.on_before_commit
            if hook is not None and hook(card) is not True:
                recorder.rejected = True
                raise CommitRejected("on_before_commit refused the save")
            before = observe(driver.screen_text)
            if not isinstance(before, Observed) or not isinstance(before.value, str):
                recorder.rejected = True
                raise CommitRejected("the screen could not be read before the save")
            already = _markers_in(before.value, self.error_markers)
            markers = tuple(m for m in self.error_markers if m not in already)
            reopen = getattr(driver, "reopen_text", None)
            check = _ScreenCheck(
                app=self.app,
                run_id=run_id,
                expected={k: v for k, v in fields.items() if _fold(v)},
                markers=markers,
                reopen=(lambda: reopen(dict(params))) if callable(reopen) else None,
            )
            state["check"] = check
            state["commit_target"] = target
            state["settle"] = self._settler(check, driver).run(
                lambda: driver.click(target),
                app=self.app,
                item_key=item_key,
                lease=lease,
                claim=claim,
            )

        recorder = _Recorder(driver, on_submit)
        calls = {"n": 0}
        with lease.keep_alive(claim):
            outcome = observe(lambda: self._drive_agent(recorder, params, calls))
        settled: SettleResult | None = state.get("settle")
        if settled is None:
            lease.release(claim, note="run 1 ended before a save")
            if recorder.rejected:
                reason = "the save was refused before it was sent"
            elif isinstance(outcome, Errored):
                reason = (
                    f"agent stopped before a save: {outcome.exc_type}: {outcome.reason}"
                )
            else:
                reason = "agent finished without a save"
            return self._result(
                AutoRunOutcome.STOPPED,
                "cold",
                item_key=item_key,
                reason=reason,
                params=params,
                agent_calls=calls["n"],
            )
        check = state["check"]
        if not self._confirmed(settled, check):
            return self._unconfirmed(
                settled, check, "cold", item_key, params, agent_calls=calls["n"]
            )
        if recorder.rejected or isinstance(outcome, Errored):
            # The save landed and was checked, but the agent did more after it
            # (a second save, an error). Don't compile a trace that isn't one save.
            why = "a second save was refused" if recorder.rejected else outcome.reason
            return self._result(
                AutoRunOutcome.VERIFIED,
                "cold",
                item_key=item_key,
                reason=f"saved and checked ({check.reason}); not compiled: {why}",
                params=params,
                agent_calls=calls["n"],
                submits=settled.submits,
                checked_how=check.checked_how,
                settle=settled,
            )
        program, why_not = self._compile(
            recorder.steps, state["commit_target"], params, key_fields, check
        )
        path = self._save_program(program) if program is not None else None
        return self._result(
            AutoRunOutcome.VERIFIED,
            "cold",
            item_key=item_key,
            reason=f"saved and checked ({check.reason}); "
            + ("compiled" if program is not None else f"not compiled: {why_not}"),
            params=params,
            agent_calls=calls["n"],
            submits=settled.submits,
            checked_how=check.checked_how,
            settle=settled,
            compiled=program is not None,
            program=program,
            program_path=path,
        )

    def _drive_agent(
        self, recorder: _Recorder, params: dict[str, Any], calls: dict[str, int]
    ) -> None:
        act = getattr(self.agent, "act", None)
        if not callable(act):
            calls["n"] += 1
            self.agent(recorder, dict(params))
            return
        task = {
            "workflow_id": self.workflow_id,
            "app": self.app,
            "params": dict(params),
        }
        history: list[Any] = []
        for step in range(self.max_agent_steps):
            observation = {"screen_text": recorder.screen_text(), "step": step}
            calls["n"] += 1
            action = act(observation, task, list(history))
            kind = str(_action_field(action, "type", "action") or "").lower()
            if kind in _TERMINAL_ACTION_TYPES:
                return
            target = _action_field(action, "target", "selector", "url")
            if target is None:
                raise ValueError(f"action {kind!r} has no target")
            if kind in ("goto", "navigate"):
                recorder.goto(str(target))
            elif kind in ("fill", "type"):
                recorder.fill(
                    str(target), str(_action_field(action, "value", "text") or "")
                )
            elif kind == "submit" or (
                kind == "click" and _action_field(action, "commit")
            ):
                recorder.submit(str(target))
            elif kind == "click":
                recorder.click(str(target))
            else:
                raise ValueError(f"unknown action type {kind!r}")
            history.append(action)
        raise RuntimeError(f"agent did not finish in {self.max_agent_steps} steps")

    def _compile(
        self,
        steps: list[ProgramStep],
        commit_target: str,
        params: Mapping[str, Any],
        key_fields: tuple[str, ...],
        check: _ScreenCheck,
    ) -> tuple[CompiledProgram | None, str]:
        out: list[ProgramStep] = []
        for step in steps:
            if step.op != "fill":
                out.append(step)
                continue
            value = step.value or ""
            sources = [k for k, v in params.items() if str(v) == value]
            if len(sources) > 1 and _fold(value):
                return None, (
                    f"the value typed into {step.target} matches several "
                    f"parameters ({', '.join(sorted(sources))})"
                )
            checked = bool(_fold(value))
            if sources and _fold(value):
                out.append(
                    ProgramStep("fill", step.target, param=sources[0], check=checked)
                )
            else:
                out.append(ProgramStep("fill", step.target, value=value, check=checked))
        trace = [s.to_json() for s in steps] + [
            {"op": "submit", "target": commit_target}
        ]
        program = CompiledProgram(
            workflow_id=self.workflow_id,
            app=self.app,
            steps=tuple(out),
            commit_target=commit_target,
            params=tuple(sorted(params)),
            item_key_fields=key_fields,
            error_markers=check.markers,
            check_reopened=check.reopen is not None,
            source_trace_sha256=_sha256(trace),
        )
        return program, ""

    # -- Run 2..N -----------------------------------------------------------
    def _warm(
        self, driver: Any, params: dict[str, Any], program: CompiledProgram
    ) -> AutoRunResult:
        from openadapt_flow.verdict import Errored, observe

        if set(params) != set(program.params):
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key="",
                reason=(
                    f"params {sorted(params)} don't match the program's "
                    f"{list(program.params)}; nothing was done"
                ),
                params=params,
                program=program,
            )
        item_key = program.item_key(params)
        if program.check_reopened and not callable(
            getattr(driver, "reopen_text", None)
        ):
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key=item_key,
                reason="the program checks the reopened record, and this driver can't reopen",
                params=params,
                program=program,
            )
        lease = self._lease()
        try:
            claim = self._claim(lease, item_key)
        except LeaseUnavailable as exc:
            return self._no_lease(exc, "warm", item_key, params)
        if not claim.granted:
            return self._not_granted(claim, "warm", item_key, params)

        expected: dict[str, str] = {}
        for index, step in enumerate(program.steps):
            if step.op == "goto":
                goto = getattr(driver, "goto", None)
                if not callable(goto):
                    lease.release(claim, note="driver has no goto")
                    return self._result(
                        AutoRunOutcome.STOPPED,
                        "warm",
                        item_key=item_key,
                        reason=f"step {index}: this driver can't open {step.target}",
                        params=params,
                        program=program,
                    )
                done = observe(lambda t=step.target: goto(t))
            elif step.op == "fill":
                value = str(params[step.param]) if step.param else (step.value or "")
                if step.check:
                    expected[step.target] = value
                done = observe(lambda t=step.target, v=value: driver.fill(t, v))
            else:
                done = observe(lambda t=step.target: driver.click(t))
            if isinstance(done, Errored):
                lease.release(claim, note=f"step {index} failed before the save")
                return self._result(
                    AutoRunOutcome.STOPPED,
                    "warm",
                    item_key=item_key,
                    reason=(
                        f"step {index} ({step.op} {step.target}) failed: "
                        f"{done.exc_type}: {done.reason}; nothing was saved"
                    ),
                    params=params,
                    program=program,
                )

        reopen = getattr(driver, "reopen_text", None)
        check = _ScreenCheck(
            app=self.app,
            run_id=uuid.uuid4().hex,
            expected=expected,
            markers=program.error_markers,
            reopen=(lambda: reopen(dict(params))) if program.check_reopened else None,
        )
        settled = self._settler(check, driver).run(
            lambda: driver.click(program.commit_target),
            app=self.app,
            item_key=item_key,
            lease=lease,
            claim=claim,
        )
        if not self._confirmed(settled, check):
            return self._unconfirmed(
                settled, check, "warm", item_key, params, program=program
            )
        return self._result(
            AutoRunOutcome.VERIFIED,
            "warm",
            item_key=item_key,
            reason=f"replayed with no agent; {check.reason}",
            params=params,
            submits=settled.submits,
            checked_how=check.checked_how,
            settle=settled,
            program=program,
            program_path=self.program_path,
        )

    # -- outcomes -----------------------------------------------------------
    @staticmethod
    def _confirmed(settled: SettleResult, check: _ScreenCheck) -> bool:
        return (
            settled.outcome is SettleOutcome.COMMITTED
            and settled.lease_committed
            and check.passed
        )

    def _unconfirmed(
        self,
        settled: SettleResult,
        check: _ScreenCheck,
        mode: str,
        item_key: str,
        params: Mapping[str, Any],
        *,
        agent_calls: int = 0,
        program: CompiledProgram | None = None,
    ) -> AutoRunResult:
        return self._result(
            AutoRunOutcome.STOPPED,
            mode,
            item_key=item_key,
            reason=(
                f"save {settled.outcome.value}: {settled.reason}; "
                f"post-save check: {check.reason}"
            ),
            params=params,
            agent_calls=agent_calls,
            submits=settled.submits,
            refuted=check.refuted,
            checked_how=check.checked_how if check.refuted else "unchecked",
            settle=settled,
            program=program,
        )

    def _result(
        self,
        outcome: AutoRunOutcome,
        mode: str,
        *,
        item_key: str,
        reason: str,
        params: Mapping[str, Any],
        agent_calls: int = 0,
        submits: int = 0,
        checked_how: str = "unchecked",
        refuted: bool = False,
        settle: SettleResult | None = None,
        compiled: bool = False,
        program: CompiledProgram | None = None,
        program_path: Path | None = None,
    ) -> AutoRunResult:
        from openadapt.wrap_sdk import (
            WrapOutcome,
            _build_receipt,
            _default_signing_key,
            _sha256_hex,
        )

        if outcome is AutoRunOutcome.VERIFIED:
            wrap_outcome = WrapOutcome.CONFIRMED
        elif submits and refuted:
            wrap_outcome = WrapOutcome.REFUTED
        elif submits:
            wrap_outcome = WrapOutcome.UNCERTAIN
        else:
            wrap_outcome = WrapOutcome.BLOCKED
            checked_how = "unchecked"
        program_sha = program.sha256 if program is not None else None
        key = (
            self.signing_key if self.signing_key is not None else _default_signing_key()
        )
        receipt = _build_receipt(
            outcome=wrap_outcome,
            checked_how=checked_how,
            action=f"auto_compile:{self.workflow_id}",
            request_key=_sha256_hex({"app": self.app, "item_key": item_key}),
            arguments_sha256=_sha256_hex(dict(params)),
            dispatched=submits > 0,
            identity={
                "workflow_id": self.workflow_id,
                "app": self.app,
                "item_key": item_key,
                "mode": mode,
                "result": outcome.value,
                "agent_calls": agent_calls,
                "submits": submits,
                "program_sha256": program_sha,
            },
            declared_by={
                "workflow_id": "caller",
                "app": "caller",
                "item_key": "auto_compile",
            },
            reason=reason,
            contract_receipt_sha256=program_sha,
            signing_key=key,
        )
        return AutoRunResult(
            outcome=outcome,
            mode=mode,
            workflow_id=self.workflow_id,
            app=self.app,
            item_key=item_key,
            agent_calls=agent_calls,
            submits=submits,
            reason=reason,
            receipt=receipt,
            compiled=compiled,
            program_path=program_path,
            program_sha256=program_sha,
            settle=settle,
        )


def auto_compile(agent: Any, *, workflow_id: str, **options: Any) -> AutoCompiler:
    """``auto_compile(agent, workflow_id="new-contact").run(driver, params)``.

    See ``AutoCompiler`` for the options (``app``, ``cache_dir``, ``key``,
    ``on_before_commit``, ``signing_key``, ``lease``, ``settle_options``).
    """
    return AutoCompiler(agent, workflow_id, **options)


# ---------------------------------------------------------------------------
# sign-off before the save
# ---------------------------------------------------------------------------

_VAR_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_NOT_SENT = "(not sent)"


def zero_phi_prepare_card(
    card: StagedCard, *, card_id: str | None = None
) -> dict[str, Any]:
    """The sign-off card for ``card`` with no typed value in it.

    Each filled field is bound to the parameter it came from (``$name``), or
    to ``(not sent)`` when its value matches no single parameter. Any other
    text that contains a parameter value (a selector, the app name, the
    workflow id) is replaced by ``(not sent)`` too. The card id is random, so
    it says nothing about the record. A reviewer sees which fields will be
    saved from which parameters; the values stay on this computer.
    """
    values = [_fold(str(v)) for v in card.params.values() if _fold(str(v))]

    def scrub(text: str) -> str:
        folded = _fold(text)
        return _NOT_SENT if any(v in folded for v in values) else text

    bindings: dict[str, str] = {}
    labels: dict[str, str] = {}
    selectors: dict[str, str] = {}
    for index, (target, value) in enumerate(card.fields.items()):
        sources = [k for k, v in card.params.items() if str(v) == value]
        if len(sources) == 1 and _fold(value) and _VAR_NAME.match(sources[0]):
            bindings[str(index)] = f"${sources[0]}"
        else:
            bindings[str(index)] = _NOT_SENT
        labels[str(index)] = scrub(target)
        selectors[str(index)] = scrub(target)
    origin = ""
    for step in card.steps:
        if step.op == "goto":
            url = urllib.parse.urlsplit(step.target)
            if url.scheme and url.netloc:
                origin = f"{url.scheme}://{url.netloc}"
            break
    origin = scrub(origin or f"app:{card.app}")
    summary = scrub(
        f"{card.workflow_id}: {len(card.fields)} field(s) staged, "
        f"saved by {card.commit_target}"
    )
    return {
        "card_id": card_id or f"ac_{uuid.uuid4().hex}",
        "portal_origin": origin if origin != _NOT_SENT else "app",
        "staged_bindings": bindings,
        "unresolved_slots": [],
        "control_labels": labels,
        "control_selectors": selectors,
        "created_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "workflow_summary": summary,
        "commit_mode": "DRAFT_TO_COMMIT",
        "redacted_preview": True,
    }


class _CloudPrepareGate:
    """The callable ``cloud_prepare_gate`` returns."""

    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        *,
        timeout_s: float,
        poll_s: float,
        request_timeout_s: float,
        sleep: Callable[[float], None],
        clock: Callable[[], float],
    ) -> None:
        self.url = base_url.rstrip("/") + "/api/prepare"
        self.api_key = api_key or None
        self.timeout_s = timeout_s
        self.poll_s = poll_s
        self.request_timeout_s = request_timeout_s
        self.sleep = sleep
        self.clock = clock
        self.last_card_id: str | None = None
        self.last_status: str = "not sent"

    def _call(self, url: str, body: Mapping[str, Any] | None = None) -> Any:
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            url, data=data, headers=headers, method="POST" if data else "GET"
        )
        with urllib.request.urlopen(req, timeout=self.request_timeout_s) as resp:
            return json.loads(resp.read() or b"null")

    def __call__(self, card: StagedCard) -> bool:
        payload = zero_phi_prepare_card(card)
        card_id = payload["card_id"]
        self.last_card_id = card_id
        try:
            sent = self._call(self.url, {"type": "enqueue", "card": payload})
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self.last_status = f"not queued: {exc}"
            return False
        if not isinstance(sent, Mapping) or sent.get("accepted") is not True:
            self.last_status = f"not queued: {sent!r}"
            return False
        query = self.url + "?" + urllib.parse.urlencode({"card_id": card_id})
        deadline = self.clock() + max(0.0, self.timeout_s)
        while True:
            try:
                answer = self._call(query)
            except (urllib.error.URLError, OSError, ValueError) as exc:
                self.last_status = f"status unreadable: {exc}"
                return False
            status = answer.get("status") if isinstance(answer, Mapping) else None
            if not isinstance(answer, Mapping) or answer.get("card_id") != card_id:
                self.last_status = f"status for another card: {answer!r}"
                return False
            self.last_status = str(status)
            if status == "approved":
                return True
            if status != "pending":
                return False
            if self.clock() >= deadline:
                self.last_status = "timed out while pending"
                return False
            self.sleep(self.poll_s)


def cloud_prepare_gate(
    base_url: str,
    api_key: str | None = None,
    *,
    timeout_s: float = 600.0,
    poll_s: float = 2.0,
    request_timeout_s: float = 10.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[StagedCard], bool]:
    """An ``on_before_commit`` that waits for a person to sign off the save.

    It posts ``{"type": "enqueue", "card": zero_phi_prepare_card(card)}`` to
    ``<base_url>/api/prepare`` (``Authorization: Bearer <api_key>``), then
    polls ``GET <base_url>/api/prepare?card_id=<id>`` every ``poll_s``. It
    returns True only when the status is ``approved``. ``rejected``,
    ``not_found``, an answer for a different card, any HTTP or network error,
    and ``timeout_s`` passing while ``pending`` all return False, and then
    ``auto_compile`` sends nothing.

    The returned callable keeps ``last_card_id`` and ``last_status`` for logs.
    """
    return _CloudPrepareGate(
        base_url,
        api_key,
        timeout_s=timeout_s,
        poll_s=poll_s,
        request_timeout_s=request_timeout_s,
        sleep=sleep,
        clock=clock,
    )
