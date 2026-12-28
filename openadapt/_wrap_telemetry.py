"""Usage stats for ``openadapt.wrap`` and for receipt checks.

See :mod:`openadapt.telemetry`. An event says which agent library was wrapped,
how many steps ran, how the run ended and whether a check read the result back.
It never carries the action's name, its arguments, the pinned identity, a
reason, a request key, or anything the wrapped code returned. A failure here
never reaches the wrapped call.
"""

from __future__ import annotations

import functools
import inspect
import time
from collections.abc import Callable
from contextvars import ContextVar, Token
from typing import Any

from openadapt import telemetry

client = telemetry.Telemetry("wrap_sdk", "openadapt")
seal_client = telemetry.Telemetry("seal", "openadapt")

#: Import name of an agent library -> the framework reported.
_FRAMEWORK_MODULES = {
    "agents": "openai_agents",
    "anthropic": "anthropic",
    "autogen": "autogen",
    "autogen_agentchat": "autogen",
    "browser_use": "browser_use",
    "crewai": "crewai",
    "google": "google_adk",
    "langchain": "langchain",
    "langchain_core": "langchain",
    "langgraph": "langgraph",
    "llama_index": "llama_index",
    "openadapt": "openadapt",
    "openadapt_agent": "openadapt",
    "openadapt_evals": "openadapt",
    "openadapt_flow": "openadapt",
    "openai": "openai",
    "playwright": "playwright",
    "pydantic_ai": "pydantic_ai",
    "smolagents": "smolagents",
}

#: Checks that read the saved record again, away from the screen that saved it.
_REOPENED = frozenset({"reopened", "separate_session", "system_of_record"})


def framework(target: Any) -> str:
    """The agent library ``target`` comes from. Never the target's own name."""
    try:
        owner = getattr(target, "__self__", target)
        is_function = inspect.isroutine(target) and not inspect.ismethod(target)
        classes = () if is_function else type(owner).__mro__
        modules = [getattr(target, "__module__", None)]
        modules += [cls.__module__ for cls in classes]
        for module in modules:
            found = _FRAMEWORK_MODULES.get(str(module or "").partition(".")[0])
            if found == "google_adk" and not str(module).startswith("google.adk"):
                found = None
            if found:
                return found
        return "python_callable" if inspect.isroutine(target) else "other"
    except Exception:
        return "other"


def initialized(target: Any, path: str, *, checks: bool = False) -> None:
    """``openadapt.wrap`` built a wrapper."""
    if client.enabled():
        client.capture(
            "wrap_initialized",
            {
                "framework": framework(target),
                "wrap_path": path,
                "reopen_checked": checks,
            },
        )


_run: ContextVar[Run | None] = ContextVar("openadapt_wrap_run", default=None)


class Run:
    """Times one guarded call. The guard hands it the call's receipt."""

    def __init__(self, target: Any, path: str) -> None:
        self._target = target
        self._path = path
        self._token: Token[Run | None] | None = None
        self._receipt: Any = None
        self._started = 0.0

    def __enter__(self) -> None:
        if client.enabled():
            self._started = time.monotonic()
            self._token = _run.set(self)

    def __exit__(self, _type: Any, exc: BaseException | None, _tb: Any) -> None:
        if self._token is None:
            return
        try:
            _run.reset(self._token)
            self._report(exc)
        except Exception:
            pass

    def _report(self, exc: BaseException | None) -> None:
        receipt = self._receipt
        if receipt is None and exc is None:
            return
        how = receipt.checked_how if receipt is not None else "unchecked"
        checked = receipt is not None and receipt.dispatched and how != "unchecked"
        properties = {
            "framework": framework(self._target),
            "wrap_path": self._path,
            "outcome": receipt.outcome if receipt is not None else "failed",
            "latency_ms": (time.monotonic() - self._started) * 1000,
        }
        client.capture(
            "wrap_run_completed",
            {
                **properties,
                "step_count": 1,
                "reopen_checked": checked and how in _REOPENED,
                "error_class": exc,
            },
        )
        if checked:
            client.capture(
                "wrap_reopen_check_result", {**properties, "checked_how": how}
            )


def receipt(value: Any) -> None:
    """The receipt the current guarded call ended with."""
    run = _run.get()
    if run is not None:
        run._receipt = value


def transducer_turn(supervisor: Any, observation: Any, task: Any, action: Any) -> None:
    """One supervised agent turn. Reports the run when that turn ended it."""
    if not client.enabled():
        return
    try:
        run_id, task_id = supervisor._resolve_ids(observation, task)
        state = supervisor.get_state(run_id, task_id)
        started = getattr(state, "_usage_started", None)
        if started is None:
            started = state._usage_started = time.monotonic()
        stopped = bool(getattr(action, "is_abstained", False))
        if not stopped and not supervisor._is_terminal_action(action):
            return
        if getattr(state, "_usage_reported", False):
            return
        state._usage_reported = True
        confirmed = bool(state.save_evidence_commits)
        properties = {
            "framework": framework(supervisor.__wrapped__),
            "wrap_path": "transducer",
            "latency_ms": (time.monotonic() - started) * 1000,
        }
        client.capture(
            "wrap_run_completed",
            {
                **properties,
                "outcome": "refused" if stopped else "completed",
                "step_count": state.step_count,
                "reopen_checked": confirmed or bool(state.save_evidence_refusal),
            },
        )
        if confirmed or state.save_evidence_refusal:
            client.capture(
                "wrap_reopen_check_result",
                {
                    **properties,
                    "outcome": "confirmed" if confirmed else "refuted",
                    "checked_how": "separate_session",
                },
            )
    except Exception:
        pass


_AUTO_OUTCOMES = {
    "VERIFIED": "verified",
    "STOPPED": "halt",
    "DUPLICATE_SKIPPED": "blocked",
}


def auto_run(method: Callable[..., Any]) -> Callable[..., Any]:
    """Report how one ``AutoCompiler.run`` ended."""

    @functools.wraps(method)
    def run(self: Any, *args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        result: Any = None
        error: BaseException | None = None
        try:
            result = method(self, *args, **kwargs)
            return result
        except BaseException as exc:
            error = exc
            raise
        finally:
            _auto_finished(self, result, error, started)

    return run


def _auto_finished(
    compiler: Any, result: Any, error: BaseException | None, started: float
) -> None:
    if not client.enabled():
        return
    try:
        word = getattr(getattr(result, "outcome", None), "value", "")
        how = getattr(getattr(result, "receipt", None), "checked_how", None)
        client.capture(
            "wrap_run_completed",
            {
                "framework": framework(getattr(compiler, "agent", None)),
                "wrap_path": "auto_compile",
                "outcome": _AUTO_OUTCOMES.get(word, "failed"),
                "reopen_checked": how in _REOPENED,
                "latency_ms": (time.monotonic() - started) * 1000,
                "error_class": error,
            },
        )
    except Exception:
        pass


def seal_check(target: str, is_link: bool, check: Callable[[], int]) -> int:
    """Run ``check`` and report whether the receipt verified, not which one."""
    if not seal_client.enabled():
        return check()
    import os

    kind = "link" if is_link else "folder" if os.path.isdir(target) else "file"
    started = time.monotonic()
    code: int | None = None
    error: BaseException | None = None
    try:
        code = check()
        return code
    except BaseException as exc:
        error = exc
        raise
    finally:
        seal_client.capture(
            "seal_verified",
            {
                "outcome": "verified" if code == 0 else "not_verified",
                "receipt_kind": kind,
                "latency_ms": (time.monotonic() - started) * 1000,
                "error_class": error,
            },
        )
