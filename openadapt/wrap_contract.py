"""What a wrapped object enforces, and which ``wrap()`` options each path takes.

``openadapt.wrap`` picks one of four paths from what it is given:

* ``callable``: a function or coroutine, guarded by a ``WrapLedger``;
* ``proxy``: an object with ``.run`` / ``.step``, each method guarded the same way;
* ``transducer``: an agent with ``.act(observation, task, history)``, run by
  ``SimplexTransducer``;
* ``auto_compile``: an agent whose first good run is compiled and replayed.

A ``callable`` or ``proxy`` given ``contract=`` reports the path ``contract``.

Each path enforces only some of ``wrap()``'s options. ``reject_unenforced``
raises ``WrapOptionError`` for an option the chosen path would otherwise
ignore, so a protection the caller asked for is never silently dropped.

Every wrapped object has ``.capabilities()``, which returns a
``WrapCapabilities``: where the record of uncertain saves is kept, whether
workers share one queue, how saves are checked, what happens to a save whose
outcome is unknown, whether receipts are signed, and whether a pre-egress
privacy boundary masks what leaves this computer.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal

__all__ = [
    "WrapCapabilities",
    "WrapOptionError",
    "auto_compile_capabilities",
    "check_pre_egress_boundary",
    "enforce_executor_data_policy",
    "executor_capabilities",
    "guard_capabilities",
    "pre_egress_kind",
    "reject_unenforced",
    "transducer_capabilities",
]

DispatchPath = Literal["callable", "proxy", "transducer", "auto_compile", "contract"]
Durability = Literal["persistent_wal", "file_ledger", "memory_only"]
SharedCoordination = Literal[
    "sqlite_work_lease", "remote_work_lease", "process_local_only", "none"
]
UncertainSubmission = Literal["hold_and_reconcile", "hold_only", "caller_handled"]
EvidenceSigning = Literal["ed25519_local_key", "unsigned"]
PreEgress = Literal["none", "tokenized", "tokenized_window_allowlist"]


class WrapOptionError(ValueError, TypeError):
    """A ``wrap()`` option the chosen path can't enforce.

    A ``ValueError`` and, for callers that caught the older error, a
    ``TypeError``.
    """


_DURABILITY = {
    "persistent_wal": "Saves are logged to a write-ahead file, so a restart "
    "knows which saves may have landed.",
    "file_ledger": "Uncertain saves are recorded in a file, so a restart "
    "still refuses to repeat them.",
    "memory_only": "Uncertain saves are remembered only in memory; a restart "
    "forgets them.",
}
_COORDINATION = {
    "sqlite_work_lease": "Workers share one queue through a SQLite lease file; "
    "each item is claimed before it is saved.",
    "remote_work_lease": "Workers share one queue through a lease server; "
    "each item is claimed before it is saved.",
    "process_local_only": "Repeats are stopped only inside this process; "
    "other workers are not coordinated.",
    "none": "Nothing stops a repeated save.",
}
_UNCERTAIN = {
    "hold_and_reconcile": "A save with an unknown outcome is held and checked "
    "again before anything is sent.",
    "hold_only": "A save with an unknown outcome is held until someone releases it.",
    "caller_handled": "A save with an unknown outcome is not held; the caller "
    "decides whether to retry.",
}
_SIGNING = {
    "ed25519_local_key": "Receipts are signed with an Ed25519 key.",
    "unsigned": "Receipts are not signed.",
}
_PRE_EGRESS = {
    "tokenized": "Sensitive values are replaced with session tokens before "
    "anything leaves this computer, and restored only for local input.",
    "tokenized_window_allowlist": "Sensitive values are replaced with session "
    "tokens before anything leaves this computer, restored only for local "
    "input, and nothing is captured while an unapproved window is showing.",
}


@dataclass(frozen=True)
class WrapCapabilities:
    """What one wrapped object enforces. ``str()`` reads it in plain English."""

    dispatch_path: DispatchPath
    durability: Durability
    shared_coordination: SharedCoordination
    require_work_identity: bool
    post_save_check: str
    uncertain_submission: UncertainSubmission
    evidence_signing: EvidenceSigning
    #: Set only when ``wrap(..., pre_egress_boundary=...)`` was given.
    pre_egress_boundary: PreEgress = "none"

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        if self.pre_egress_boundary == "none":
            # Left out when unused, so reports written before the option
            # existed keep their shape.
            del out["pre_egress_boundary"]
        return out

    def format_report(self) -> str:
        check = (
            "Saves are not checked after they are sent."
            if self.post_save_check == "none"
            else f"Saves are checked after they are sent ({self.post_save_check})."
        )
        lines = [
            f"Path: {self.dispatch_path}",
            _DURABILITY[self.durability],
            _COORDINATION[self.shared_coordination],
        ]
        if self.require_work_identity:
            lines.append("A save whose task names no work item is refused.")
        lines += [
            check,
            _UNCERTAIN[self.uncertain_submission],
            _SIGNING[self.evidence_signing],
        ]
        if self.pre_egress_boundary != "none":
            lines.append(_PRE_EGRESS[self.pre_egress_boundary])
        return "\n".join(lines)

    def __str__(self) -> str:
        return self.format_report()


# -- capability reports ------------------------------------------------------


def pre_egress_kind(boundary: Any) -> PreEgress:
    """The capability code for a ``pre_egress_boundary`` (``none`` without one)."""
    if boundary is None:
        return "none"
    kind = boundary.describe()
    if kind not in _PRE_EGRESS:
        raise WrapOptionError(
            "pre_egress_boundary.describe() must return 'tokenized' or "
            "'tokenized_window_allowlist'"
        )
    return kind  # type: ignore[no-any-return]


def check_pre_egress_boundary(boundary: Any) -> None:
    """Refuse an object that can't act as a pre-egress boundary."""
    for method in ("describe", "wrap_tool", "wrap_act_agent"):
        if not callable(getattr(boundary, method, None)):
            raise WrapOptionError(
                f"pre_egress_boundary must provide .{method}(); pass a "
                "PreEgressBoundary"
            )
    pre_egress_kind(boundary)


def _lease_kind(lease: Any) -> SharedCoordination:
    from openadapt.transducer_concurrency import SharedWorkLease

    if lease is None:
        return "process_local_only"
    return (
        "sqlite_work_lease"
        if isinstance(lease, SharedWorkLease)
        else "remote_work_lease"
    )


def guard_capabilities(guard: Any, dispatch_path: DispatchPath) -> WrapCapabilities:
    """The report for a function or ``.run``/``.step`` agent (a ``_CallableGuard``)."""
    holds = guard.block_uncertain_retries
    checked = guard.default_checked_how
    if guard.contract_bridge is not None:
        dispatch_path = "contract"
    return WrapCapabilities(
        dispatch_path=dispatch_path,
        durability="file_ledger" if guard.ledger.path is not None else "memory_only",
        shared_coordination=(
            "process_local_only" if holds or guard.idempotent else "none"
        ),
        require_work_identity=False,
        post_save_check="none" if checked == "unchecked" else checked,
        uncertain_submission="hold_only" if holds else "caller_handled",
        evidence_signing=(
            "unsigned" if guard.signing_key is None else "ed25519_local_key"
        ),
        pre_egress_boundary=pre_egress_kind(
            getattr(guard, "pre_egress_boundary", None)
        ),
    )


def transducer_capabilities(transducer: Any) -> WrapCapabilities:
    """The report for a ``SimplexTransducer``."""
    checks: list[str] = []
    if transducer.rung3_verifier is not None or transducer.rung2_verifier is not None:
        checks.append("caller_check")
    if transducer.reopen_executor is not None:
        checks.append("screen_readback")
    if transducer.fetch_observer is not None:
        checks.append("fresh_view_readback")
    # Without an attached check, only a verification frame the environment
    # puts in the observation can verify a save.
    check = "+".join(checks) or "verification_frame"
    lease = transducer.work_lease
    return WrapCapabilities(
        dispatch_path="transducer",
        durability="persistent_wal"
        if transducer.wal.path is not None
        else "memory_only",
        shared_coordination=_lease_kind(lease),
        require_work_identity=transducer._lease.require_work_identity,
        post_save_check=check,
        # A save with an unknown outcome stays PENDING_EFFECT or RECONCILE in
        # the WAL (and reserved on the lease); reconciling needs a check that
        # can reopen it.
        uncertain_submission="hold_and_reconcile" if checks else "hold_only",
        evidence_signing="unsigned",
        pre_egress_boundary=pre_egress_kind(
            getattr(transducer, "pre_egress_boundary", None)
        ),
    )


def auto_compile_capabilities(compiler: Any) -> WrapCapabilities:
    """The report for an ``AutoCompiler``."""
    from openadapt.transducer_concurrency import SharedWorkLease

    lease = compiler.lease
    return WrapCapabilities(
        dispatch_path="auto_compile",
        # A lease file keeps an uncertain save reserved across a restart; the
        # settle step's own record is in memory.
        durability="file_ledger"
        if isinstance(lease, SharedWorkLease)
        else "memory_only",
        shared_coordination=_lease_kind(lease),
        require_work_identity=False,
        post_save_check="screen_readback" if compiler.require_reopen else "same_screen",
        uncertain_submission="hold_and_reconcile",
        evidence_signing=(
            "unsigned" if compiler._receipt_key() is None else "ed25519_local_key"
        ),
    )


def proxy_capabilities(first_method: Any) -> WrapCapabilities:
    """The report for a ``WrappedAgentProxy``, read from one wrapped method."""
    caps: WrapCapabilities = first_method.capabilities()
    return (
        caps
        if caps.dispatch_path == "contract"
        else replace(caps, dispatch_path="proxy")
    )


# -- the model behind the agent ---------------------------------------------


def executor_capabilities(provider: str) -> Any:
    """The ``ExecutorCapabilities`` record of a computer-use provider.

    What the model sees (``sees_pixels``), whether its output becomes input
    (``controls_input``), whether this process stands between it and the
    application (``supports_action_interception``, ``allows_masked_feed``),
    whether it runs on this computer (``local_only``) and whether it may be
    used on live regulated data (``live_sensitive_allowed``). The records
    live in ``openadapt_flow.integrations.agents.executor_contract``.
    """
    from openadapt_flow.integrations.agents.executor_contract import (
        executor_capabilities as _capabilities,
    )

    return _capabilities(provider)


def enforce_executor_data_policy(provider: str, **options: Any) -> Any:
    """Refuse *provider* on data it may not see; returns its capabilities.

    Data is live unless ``data_scope="synthetic_rehearsal"`` and
    ``synthetic_rehearsal=True`` are both given. A provider whose record says
    ``live_sensitive_allowed=False`` raises ``LiveSensitivePolicyError``
    (``SkydiveLivePolicyError`` for ``openai_skydive``) on live data.
    """
    from openadapt_flow.integrations.agents.executor_contract import (
        enforce_data_policy,
    )

    return enforce_data_policy(provider, **options)


# -- options each path enforces ---------------------------------------------

_GUARD_HINT = (
    "it applies to functions and .run/.step agents; an .act agent's saves are "
    "checked by rung3_verifier=, rung2_verifier= or reopen_executor= and "
    "logged by wal=WriteAheadSagaLog(path)"
)
_SIGNING_HINT = (
    "SimplexTransducer receipts are not signed; leave signing_key unset or "
    "pass signing_key=False"
)
_CONTRACT_ONLY_HINT = "it is used only together with contract="
_TRANSDUCER_HINT = (
    "it applies to agents exposing .act(observation, task, history); for a "
    "function, check the save with check= and record it with ledger="
)
_PRE_EGRESS_HINT = (
    "it applies to a function a model calls as a tool and to agents exposing "
    ".act; for a .run/.step agent, put the boundary around the model call "
    "inside the agent"
)
#: Options a ``.run``/``.step`` proxy can't enforce.
PROXY_UNENFORCED: Mapping[str, str] = {"pre_egress_boundary": _PRE_EGRESS_HINT}

_LEASE_HINT = (
    "it applies to agents exposing .act; for a function use "
    "BoundedSettleAndReconcile(...).run(submit, lease=...)"
)

#: Options only a function or ``.run``/``.step`` guard enforces.
GUARD_OPTIONS: Mapping[str, str] = {
    **dict.fromkeys(
        (
            "check",
            "expect",
            "checked_how",
            "identity_keys",
            "contract",
            "ledger",
            "idempotent",
            "block_uncertain_retries",
            "return_receipt",
            "on_block",
            "on_unverified",
            "name",
        ),
        _GUARD_HINT,
    ),
    "agent_id": _CONTRACT_ONLY_HINT,
    "workdir": _CONTRACT_ONLY_HINT,
}

#: Options only ``SimplexTransducer`` enforces.
TRANSDUCER_OPTIONS: Mapping[str, str] = {
    **dict.fromkeys(
        (
            "supervisor_config",
            "decision_resolver",
            "vault",
            "wal",
            "cartridge_store",
            "cartridge",
            "rung3_verifier",
            "rung2_verifier",
            "reopen_executor",
            "macro_store",
            "regression_test_runner",
            "protected_oracle_paths",
            "workspace_root",
            "item_auditor",
            "on_stall_escalate",
            "micro_handoff_resolver",
            "completeness_auditor",
            "container_tx",
            "container_exec_fn",
            "sop_contract",
            "dual_egress",
            "compounding_handoff",
            "fetch_observer",
        ),
        _TRANSDUCER_HINT,
    ),
    "work_lease": _LEASE_HINT,
    "require_work_identity": _LEASE_HINT,
}


def is_set(value: Any, default: Any) -> bool:
    """Whether a caller changed an option from its default.

    An empty collection where the default is empty or None counts as unset.
    """
    if value is default:
        return False
    if default is None:
        return value is not None
    empty = isinstance(value, Collection) and not isinstance(value, str) and not value
    if empty and isinstance(default, Collection) and not default:
        return False
    return bool(value != default)


def reject_unenforced(
    path: DispatchPath,
    unenforced: Mapping[str, str],
    bound: Mapping[str, Any],
    defaults: Mapping[str, Any],
    *,
    allowed: Collection[str] = (),
) -> None:
    """Raise ``WrapOptionError`` for each option set that *path* would ignore."""
    problems = [
        f"{name}= ({hint})"
        for name, hint in unenforced.items()
        if name not in allowed and is_set(bound.get(name), defaults.get(name))
    ]
    if path == "transducer" and bound.get("signing_key") not in (None, False):
        problems.append(f"signing_key= ({_SIGNING_HINT})")
    if problems:
        raise WrapOptionError(
            f"wrap() chose the {path!r} path, which can't enforce: "
            + "; ".join(problems)
        )
