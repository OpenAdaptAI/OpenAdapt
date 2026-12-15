"""Run a fixed task through the existing agent-to-skill cache."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from openadapt_flow.wrap.checkpoint_spec import (
    CheckpointSpec as CheckpointSpec,
)
from openadapt_flow.wrap.checkpoint_spec import (
    compile_checkpoint_spec as compile_checkpoint_spec,
)
from openadapt_flow.wrap.dirty_and_provenance import (
    DirtyBufferMonitor as DirtyBufferMonitor,
)
from openadapt_flow.wrap.dirty_and_provenance import (
    SsaIdentifierGuard as SsaIdentifierGuard,
)
from openadapt_flow.wrap.entity_ledger import (
    CheckpointEnforcer as CheckpointEnforcer,
)
from openadapt_flow.wrap.entity_ledger import (
    EntityLedger as EntityLedger,
)
from openadapt_flow.wrap.hit_test_oracle import (
    evaluate_hit_test as evaluate_hit_test,
)
from openadapt_flow.wrap.hit_test_oracle import (
    evaluate_post_click_delta as evaluate_post_click_delta,
)
from openadapt_flow.wrap.hit_test_oracle import (
    safe_click_preflight as safe_click_preflight,
)
from openadapt_flow.wrap.origin_firewall import (
    OriginCapabilityFirewall as OriginCapabilityFirewall,
)

if TYPE_CHECKING:
    # Imported lazily: the agent integrations pull in POSIX-only modules,
    # and building the openadapt-flow parser imports this package.
    from openadapt_flow.integrations.agents.skills import SkillRun

_PARAMETER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


class TaskArgumentsError(ValueError):
    """The call does not supply the task's declared inputs."""


class TaskCache(Protocol):
    """The existing SkillCache entry point used by the wrapper."""

    def run(self, prompt: str, params: Mapping[str, Any], agent: Any) -> SkillRun: ...

    def key(self, prompt: str, params: Mapping[str, Any]) -> dict[str, Any]: ...


class WrappedTask:
    """Expose one operator-configured task to a CLI or an MCP client.

    Callers supply input values. The instruction, record checks, cache and
    provider belong to the local operator. Execution stays in SkillCache,
    including its compiler, verifier, admission and emitted replay tool.
    """

    def __init__(
        self,
        *,
        cache: TaskCache,
        agent: Any,
        instruction: str,
        parameters: Sequence[str],
        runs_dir: str | Path = "~/.openadapt/wrap/runs",
    ) -> None:
        names = tuple(parameters)
        if not isinstance(instruction, str) or not instruction.strip():
            raise ValueError("the task needs an instruction")
        if isinstance(parameters, (str, bytes)) or any(
            not isinstance(name, str) or not _PARAMETER.fullmatch(name)
            for name in names
        ):
            raise ValueError("task parameter names must be identifiers")
        if len(names) != len(set(names)):
            raise ValueError("task parameter names must be unique")
        self.cache = cache
        self.agent = agent
        self.instruction = instruction
        self.parameters = names
        self._lock = threading.Lock()
        self.runs_dir = Path(runs_dir).expanduser()

    def input_schema(self) -> dict[str, Any]:
        """The complete input surface exposed to a calling agent."""
        return {
            "type": "object",
            "properties": {name: {"type": "string"} for name in self.parameters},
            "required": list(self.parameters),
            "additionalProperties": False,
        }

    def run(self, arguments: Mapping[str, Any]) -> SkillRun:
        """Execute once, preserving the cache's actual outcome and receipt.

        This method does not retry a failed or interrupted run. Transport
        request ownership is handled by the caller's existing run ledger.
        """
        values = self._values(arguments)
        # A before/after read pair must not straddle another run of this task.
        with self._lock:
            return self.cache.run(self.instruction, values, self.agent)

    def _values(self, arguments: Mapping[str, Any]) -> dict[str, str]:
        if not isinstance(arguments, Mapping) or set(arguments) != set(self.parameters):
            raise TaskArgumentsError("supply exactly the task's declared parameters")
        values = dict(arguments)
        if any(not isinstance(value, str) for value in values.values()):
            raise TaskArgumentsError("task parameter values must be strings")
        return values

    def _workflow(self, values: Mapping[str, str]) -> str:
        identity = self.cache.key(self.instruction, values)
        return (
            "wrap:"
            + hashlib.sha256(
                json.dumps(identity, sort_keys=True).encode("utf-8")
            ).hexdigest()
        )

    def verify_reply(
        self, request_id: str, arguments: Mapping[str, Any], reply: dict[str, Any]
    ) -> dict[str, Any]:
        """Strict local request/receipt readback against the normal RunStore.

        The caller supplies its actual expected request and arguments, not an
        arbitrary purported run record. UNBOUND and REFUSED never pass. This
        checks local association, not a signing issuer or store completeness.

        Note: A BOUND return status certifies local request/receipt association
        and byte integrity against the stored run record, but does not mean the
        underlying execution succeeded or verified; callers must still check
        ``reply['verified']`` and ``reply['receipt_outcome']``.
        """
        from openadapt_flow.agent.runs import RunStore
        from openadapt_flow.request_binding import BindingError, verify_receipt_binding

        if (
            type(request_id) is not str
            or not request_id.strip()
            or len(request_id) > 128
        ):
            raise BindingError("request_reference")
        values = self._values(arguments)
        if type(reply) is not dict or reply.get("request_id") != request_id:
            raise BindingError("terminal_request")
        store = RunStore(self.runs_dir)
        record = store.read(reply.get("run_id", ""))
        if record is None or record.get("request_id") != request_id:
            raise BindingError("terminal_request")
        workflow = self._workflow(values)
        if record.get("workflow") != workflow or record.get(
            "fingerprint"
        ) != store.fingerprint(workflow, values):
            raise BindingError("terminal_workflow")
        root_reader = getattr(self.cache, "receipt_root", None)
        root = root_reader(self.instruction, values) if callable(root_reader) else None
        if not isinstance(root, Path):
            raise BindingError("receipt_unbound")
        return verify_receipt_binding(record, reply, root)

    def call(self, request_id: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Reserve a transport request through the existing durable RunStore.

        Retrying the same request reads its original outcome. An interrupted
        owner leaves a reservation for reconciliation, never another write.

        ``verified`` remains the cache's effect result. ``receipt_binding``
        separately states whether its receipt is associated with this actual
        request and durable byte digest. First-run, direct and legacy results
        may be UNBOUND; that is never a successful request-binding check. Use
        :meth:`verify_reply` with the actual request and arguments for a
        strict local readback. These bindings do not verify a signing issuer.
        """
        from openadapt_flow.agent.runs import RunStore
        from openadapt_flow.request_binding import (
            BINDING_SCHEMA,
            BindingError,
            RequestContext,
            capture_receipt_binding,
            request_scope,
            unbound,
        )

        if (
            not isinstance(request_id, str)
            or not request_id.strip()
            or len(request_id) > 128
        ):
            raise TaskArgumentsError("request_id must contain 1 to 128 characters")
        values = self._values(arguments)
        workflow = self._workflow(values)
        store = RunStore(self.runs_dir)
        begin = store.begin(
            request_id=request_id, workflow=workflow, inputs=values, mode="skill-cache"
        )
        envelope: dict[str, Any] = {
            "request_id": request_id,
            "run_id": begin.run_id,
            "replayed": begin.kind == "replay",
        }
        if begin.kind != "new":
            if begin.kind == "conflict":
                return dict(envelope, status="REQUEST_ID_CONFLICT", verified=False)
            if begin.kind == "retry_limit":
                # Every earlier attempt proved nothing was written; there is
                # nothing to reconcile, only a cause to fix.
                return dict(envelope, status="RETRY_LIMIT", verified=False)
            record = begin.record or {}
            result = record.get("result")
            if record.get("state") == "finished" and isinstance(result, dict):
                replay = dict(result, replayed=True)
                if "receipt_binding" not in replay:
                    replay["receipt_binding"] = unbound("LEGACY_TERMINAL")
                return replay
            return dict(envelope, status="RECONCILIATION_REQUIRED", verified=False)
        assert begin.record is not None
        from openadapt_flow.jit.compile_agent import AppNotOpened

        reason = "cached_tool_result"
        try:
            context = RequestContext.from_record(begin.record)
            with request_scope(context):
                result = dict(envelope, **_result(self.run(values), self.agent))
                try:
                    root_reader = getattr(self.cache, "receipt_root", None)
                    root = (
                        root_reader(self.instruction, values)
                        if callable(root_reader)
                        else None
                    )
                    if root is not None and not isinstance(root, Path):
                        raise TypeError("receipt root must be a Path")
                    result["receipt_binding"] = capture_receipt_binding(
                        result, context, root
                    )
                except BindingError as exc:
                    binding = {
                        "schema": BINDING_SCHEMA,
                        "status": "REFUSED",
                        "reason": "RECEIPT_BINDING_UNAVAILABLE",
                    }
                    if str(exc) == "receipt_missing_request_context":
                        binding["diagnostic"] = (
                            "receipt carries no request context; if server was "
                            "emitted before #2154, re-emit with compile-agent emit"
                        )
                    result["receipt_binding"] = binding
                except Exception:
                    # Binding diagnostics never replace the actual effect result.
                    # A strict binding consumer refuses this fixed state.
                    result["receipt_binding"] = {
                        "schema": BINDING_SCHEMA,
                        "status": "REFUSED",
                        "reason": "RECEIPT_BINDING_UNAVAILABLE",
                    }
        except AppNotOpened:
            # The first run's capture never opened the app: no page loaded and
            # the agent never acted, so nothing was saved and there is nothing
            # to reconcile. The reason is retryable, so the same request can
            # run again once the app answers.
            result = dict(envelope, status="APP_UNREACHABLE", verified=False)
            reason = "app_unreachable"
        except Exception as exc:  # noqa: BLE001 - preserve uncertain writes without reflecting values
            # The call may have written before failing. A terminal, nonretryable
            # result keeps this request from being sent again. Name the error's
            # type (never its message, which can hold values) so the person can
            # find the cause.
            import sys

            # The run id carries no caller text; the request id may.
            print(
                f"openadapt wrap: run {begin.run_id} stopped with "
                f"{type(exc).__module__}.{type(exc).__name__} before it had "
                "a result; it may have written, so it is "
                "RECONCILIATION_REQUIRED",
                file=sys.stderr,
            )
            result = dict(envelope, status="RECONCILIATION_REQUIRED", verified=False)
        if "receipt_binding" not in result:
            result["receipt_binding"] = unbound("NO_RECEIPT")
        result["reason"] = reason
        # The stored result is the reply, so a retry replays all of it.
        result = self.finalize(result)
        store.finish(begin.record, result)
        return result

    def finalize(self, result: dict[str, Any]) -> dict[str, Any]:
        """The result as it is stored and returned; a caller may add fields."""
        return result


#: Skill-path statuses where no program ran, so no producer is named: no
#: admitted program, a held attempt, or no baseline to check against.
_NOTHING_RAN = frozenset(
    {"NO_ADMITTED_PROGRAM", "CACHE_HALTED", "BASELINE_UNAVAILABLE"}
)


def _agent_used(run: SkillRun, agent: Any) -> str | None:
    """Identify the agent or compiled plan that produced this wrapped run."""
    if run.path == "skill":
        # The cached path never runs the agent: either the compiled program
        # replayed, or nothing ran (see ``_NOTHING_RAN``).
        if run.status in _NOTHING_RAN:
            return None
        replay = run.replay if isinstance(run.replay, dict) else {}
        sha = replay.get("program_sha256")
        return f"compiled-plan@{str(sha)[:12]}" if sha else "compiled-plan"
    if agent is None:
        return None
    command = getattr(agent, "command", None)
    if (
        isinstance(command, (list, tuple))
        and command
        and isinstance(command[0], str)
        and command[0].strip()
    ):
        return Path(command[0]).name
    for attr in ("model", "provider", "model_key_provider"):
        val = getattr(agent, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _result(run: SkillRun, agent: Any) -> dict[str, Any]:
    """Keep raw inputs, model summaries and exception text out of run records."""
    from openadapt_flow.integrations.agents.skills import _skill_usage

    model_calls, cost, usage, usage_known = _skill_usage(run.to_dict())
    if usage == [] and not usage_known:
        model_calls = None
    result = {
        "path": run.path,
        "status": run.status,
        "verified": run.verified,
        "model_calls": model_calls,
        "cost_usd": cost,
        "usage": usage,
        "usage_known": usage_known,
        "seconds": run.seconds,
        "wire_checked": run.wire_checked,
        "receipt": run.replay.get("receipt"),
        "receipt_outcome": run.replay.get("receipt_outcome"),
        "agent_used": _agent_used(run, agent),
        "verifier_adapter": "deterministic",
    }
    if run.status == "CACHE_HALTED":
        # The engine's own halt reason (a step and a check), scrubbed under
        # the local posture like any logged text.
        from openadapt_flow.privacy import scrub_text

        reason = run.replay.get("halt_reason")
        result["halt_reason"] = scrub_text(str(reason)) if reason else None
    return result
