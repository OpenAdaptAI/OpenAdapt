"""Compile a computer-use agent's first verified run into a program.

Run 1 lets a computer-use agent do the task inside the harness
(:mod:`.harness`): structural observations first, a screenshot only when the
agent asks or at a gate, and the right-record check (plus an optional hold)
before every save. The run is recorded and compiled by ``openadapt_flow.jit``.

Then, in order:

1. **Record check.** The system of record is read when the run starts and
   after it ends, through the ``verifier:`` section of ``verify.yaml``. Run 1
   passes only when exactly one record appeared, nothing else changed, the
   record carries every field the operator expected (``expect``, such as the
   patient id), and every input value landed in it. Otherwise the draft is
   set aside and nothing can be admitted.
2. **Proposed checks.** The change becomes proposed record checks
   (``record --verify``'s proposer). A person confirms them: they become the
   program's ``verify.yaml``, and the same person confirms the parameters.
3. **Admission** under the JIT lifecycle: canaries, then a registered admitter
   key, or a registered agent under a signed admission policy (self-admission
   only when that policy allows it). Without either, a person admits at a
   terminal.
4. **Emit.** An Agent Skill, an MCP server with one tool, and a one-line CLI
   command, all calling :func:`run_compiled`.

Every later run executes the admitted program with no model calls, reads each
save back through the verifier, and gets a ``verify-run`` receipt against the
confirmed checks.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, Union

from openadapt_flow.compile_agent.harness import (
    GateRequest,
    Harness,
    SaveGate,
    SurfaceHarness,
    record_readback,
)
from openadapt_flow.jit import lifecycle
from openadapt_flow.jit.compile_agent import (
    CompiledAgent,
    JitResult,
    SurfaceApp,
    TaskRequest,
    WebApp,
    compile_agent,
)
from openadapt_flow.jit.keys import CustomerModelKey
from openadapt_flow.jit.signature import TaskSignature
from openadapt_flow.privacy import task_bindings
from openadapt_flow.runtime.effects.effect import number_matches

__all__ = [
    "BACKENDS",
    "UnsupportedTarget",
    "CompileResult",
    "FirstRunCompiler",
    "RecordCheck",
    "ReplayResult",
    "SPEC_SCHEMA",
    "check_run_record",
    "compile_first_run",
    "run_compiled",
]

SPEC_SCHEMA = "openadapt.compile-agent/v1"
SPEC_FILE = "compile_agent.json"
OUT_DIR = "compiled"
PROPOSED_FILE = "verify.proposed.yaml"
CONFIRMED_FILE = "verify.yaml"
CHECKS_FILE = "record_checks.json"
TRACE_FILE = "code_action_trace.json"
AGENT_READS_FILE = "agent_reads.json"
#: Salted digests of run 1's input values, never the values. ``admit`` uses
#: them to refuse canaries that repeat run 1's values.
RUN1_VALUES_FILE = "run1_values.json"

_PLACEHOLDER_RE = re.compile(r"{([A-Za-z_][A-Za-z0-9_]*)}")

#: The surfaces ``record --backend`` drives. A web app is named by its URL;
#: every other surface by a deployment file's ``backend`` section, built by
#: :func:`~openadapt_flow.backends.factory.build_backend`.
BACKENDS = ("web", "windows", "macos", "linux", "rdp", "citrix")
#: Backend fields that hold a credential: never written to the task spec.
_SURFACE_SECRETS = ("agent_token", "rdp_password")


class UnsupportedTarget(ValueError):
    """The target can't be driven as named. Nothing ran, and compile-agent never
    falls back to a browser for a non-web app."""


def check_target(url: str, backend: str = "web") -> None:
    """Refuse a target compile-agent can't drive as named.

    A web app needs an http(s) URL. Any other surface needs its deployment
    file's ``backend`` section (``--config``), which this check doesn't read.

    Raises:
        UnsupportedTarget: an unknown backend, a non-web backend named without
            a deployment, or a URL that is not http(s).
    """

    from urllib.parse import urlsplit

    if backend not in BACKENDS:
        raise UnsupportedTarget(f"unknown backend {backend!r} (one of {BACKENDS})")
    if backend != "web":
        raise UnsupportedTarget(
            f"the {backend!r} app is named by a deployment file: pass --config "
            "deploy.yaml with its backend section. Nothing ran."
        )
    if urlsplit(url).scheme not in ("http", "https"):
        raise UnsupportedTarget(
            f"{url!r} is not an http(s) URL. Name a desktop, RDP or Citrix app "
            "with --config deploy.yaml instead. Nothing ran."
        )


PersonOrCallback = Union[str, Callable[[dict[str, Any]], Optional[str]], None]


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + f"-{uuid.uuid4().hex[:6]}"


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
    )
    return path


def _slug(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", _PLACEHOLDER_RE.sub("", text.lower()))
    return "compile-agent." + ("-".join(words[:6]) or "task")


#: The ``probe`` prefix that routes an effect to one named read
#: (:func:`openadapt_flow.runtime.effects.surfaces.surface_probe`).
_SURFACE_ROUTE = "surface="


def _claims_new_record(
    effect: Mapping[str, Any], *, count_new_only: bool = True
) -> bool:
    """Whether a proposed effect says the save adds a record (``record_written``
    with ``expected_count`` above 0); ``expected_count: 0`` says it adds none."""

    if effect.get("kind") != "record_written":
        return False
    if count_new_only and not effect.get("count_new_only"):
        return False
    return int(effect.get("expected_count", 1)) > 0


# -- the run-1 record check ------------------------------------------------------


@dataclass
class RecordCheck:
    """Whether run 1 changed exactly the record the task asked for."""

    passed: bool
    reasons: list[str]
    created: int
    changed: int
    removed: int
    #: The new record's field names (values stay in the private snapshots).
    fields: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def check_run_record(
    before: Optional[list[dict[str, Any]]],
    after: Optional[list[dict[str, Any]]],
    *,
    expect: Mapping[str, Any],
    values: Mapping[str, str],
) -> RecordCheck:
    """Run 1's change in the system of record, against what the task named.

    Passes only when one record appeared and nothing else changed, the record
    has every ``expect`` field with that value, and every input value is the
    value of one of its fields.
    """

    from openadapt_flow.record_sor import diff_snapshots

    if before is None or after is None:
        return RecordCheck(False, ["the system of record could not be read"], 0, 0, 0)
    diff = diff_snapshots(before, after)
    reasons: list[str] = []
    if len(diff.created) != 1:
        reasons.append(f"{len(diff.created)} records appeared; the task makes one")
    if diff.changed:
        reasons.append(f"{len(diff.changed)} existing records changed")
    if diff.removed:
        reasons.append(f"{len(diff.removed)} records disappeared")
    record = diff.created[0] if len(diff.created) == 1 else {}
    if record:
        for name, wanted in expect.items():
            if str(record.get(name)) != str(wanted):
                reasons.append(
                    f"the new record's {name!r} is not the one the task named "
                    "(wrong record)"
                )
        field_values = {str(v) for v in record.values() if v is not None}
        for name, value in values.items():
            if value not in field_values:
                reasons.append(f"input {name!r} is not in the new record")
    return RecordCheck(
        passed=not reasons,
        reasons=reasons,
        created=len(diff.created),
        changed=len(diff.changed),
        removed=len(diff.removed),
        fields=sorted(record),
    )


# -- results --------------------------------------------------------------------


@dataclass
class CompileResult:
    """What :func:`compile_first_run` did.

    ``status`` is ``admitted`` (later runs make no model calls), ``draft``
    (run 1 passed; checks or admission wait for a person), ``needs_person``
    (outside the agent's admission policy), or why nothing can be admitted:
    ``refused_wrong_record``, ``refused_by_hold``, ``readback_wrong_record``
    (a save landed on a record the task does not name), ``record_check_failed``,
    ``canary_failed``, ``capture_failed``, ``unsupported``, ``scope_refused``
    (run 1 went outside the task's declared scope), ``readback_refused``
    (the system of record did not show exactly the declared write).
    """

    status: str
    dir: Path
    task_key: str
    detail: Optional[str] = None
    run1: dict[str, Any] = field(default_factory=dict)
    record_check: Optional[dict[str, Any]] = None
    proposed_checks: Optional[Path] = None
    confirmed_checks: Optional[Path] = None
    admission: Optional[dict[str, Any]] = None
    emitted: dict[str, Any] = field(default_factory=dict)

    @property
    def admitted(self) -> bool:
        return self.status == "admitted"

    def to_dict(self) -> dict[str, Any]:
        out = dict(self.__dict__)
        for key in ("dir", "proposed_checks", "confirmed_checks"):
            out[key] = str(out[key]) if out[key] is not None else None
        return out


@dataclass
class ReplayResult:
    """One run of an admitted program."""

    status: str
    verified: bool
    model_calls: Optional[int]
    seconds: float
    run_dir: Optional[Path]
    receipt_outcome: Optional[str] = None
    receipt: Optional[Path] = None
    halt_reason: Optional[str] = None
    detail: Optional[str] = None
    inbox_item: Optional[Path] = None

    def to_dict(self) -> dict[str, Any]:
        out = dict(self.__dict__)
        for key in ("run_dir", "receipt", "inbox_item"):
            out[key] = str(out[key]) if out[key] is not None else None
        known_zero = type(self.model_calls) is int and self.model_calls == 0
        out["usage"] = [] if known_zero else None
        out["usage_known"] = known_zero
        return out


# -- the agent the JIT records ----------------------------------------------------


class _HarnessedAgent:
    """What ``compile_agent`` records: the inner agent, driving the harness."""

    def __init__(
        self,
        inner: Any,
        *,
        gate: SaveGate,
        keep: Sequence[str],
        evidence_dir: Path,
        principal_id: Optional[str],
        bindings: Optional[Mapping[str, str]] = None,
        readback: Optional[Callable[[], Any]] = None,
        metadata_url: Optional[str] = None,
    ) -> None:
        self.inner = inner
        #: Read after every save that goes through the gate (harness module).
        self.readback = readback
        self.dialect = str(inner.dialect)
        self.gate = gate
        self.keep = list(keep)
        self.bindings = dict(bindings or {})
        self.evidence_dir = evidence_dir
        self.principal_id = principal_id
        self.harness: Optional[Union[Harness, SurfaceHarness]] = None
        self.ledger: Any = None
        self.error: Optional[str] = None
        self.metadata_url = metadata_url
        self.network_metadata: Optional[dict[str, Any]] = None

    @property
    def requires_model_key(self) -> bool:
        return bool(getattr(self.inner, "requires_model_key", True))

    def run(self, request: TaskRequest, computer: Any) -> None:
        # A browser page gets the DOM harness; any other surface (a native
        # window, an RDP or Citrix client window) gets the surface harness.
        harness_type = Harness if computer.page is not None else SurfaceHarness
        if self.readback is not None and hasattr(self.readback, "withheld"):
            session = getattr(computer, "session", None)
            self.readback.withheld = lambda: getattr(session, "withheld_params", ())
        self.harness = harness_type(
            computer,
            self.gate,
            keep=self.keep,
            evidence_dir=self.evidence_dir,
            readback=self.readback,
            bindings=self.bindings,
        )
        from openadapt_flow.compile_agent.network_metadata import NetworkMetadata

        metadata = NetworkMetadata(computer.page, target_url=self.metadata_url)
        try:
            with metadata:
                self._drive(request)
        finally:
            self.network_metadata = metadata.summary()

    def _drive(self, request: TaskRequest) -> None:
        try:
            if self.readback is not None:
                from openadapt_flow.compile_agent.harness import _start_readback

                _start_readback(self.harness)
            self.ledger = self.inner.drive(request, self.harness)
        except BaseException as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            self.ledger = getattr(self.inner, "last_ledger", None)
            raise


# -- the pipeline -------------------------------------------------------------------


class FirstRunCompiler:
    """One task's compile-agent state, on disk under ``<cache_dir>/<task key>``.

    :func:`compile_first_run` runs every step. Use the steps when a person confirms
    later: :meth:`record`, :meth:`confirm_checks`, :meth:`admit`, :meth:`emit`,
    then :meth:`run` for every later run.
    """

    def __init__(
        self,
        prompt: str,
        *,
        params: Sequence[str],
        url: Optional[str] = None,
        verify: Union[str, Path],
        expect: Mapping[str, Any],
        on_screen: Sequence[str],
        task_id: Optional[str] = None,
        policy: str = "clinical-write",
        cache_dir: Union[str, Path] = ".openadapt-compile-agent",
        key_dir: Optional[Union[str, Path]] = None,
        reset: Optional[Callable[[], None]] = None,
        headless: bool = True,
        on_warning: Optional[Callable[[str], None]] = None,
        model_key: Optional[CustomerModelKey] = None,
        backend: str = "web",
        surface: Optional[Mapping[str, Any]] = None,
        surface_config: Optional[Union[str, Path]] = None,
        open_backend: Optional[Callable[[Any], Any]] = None,
        allow_origins: Sequence[str] = (),
        constants: Sequence[str] = (),
        write_adapter: Optional[Any] = None,
        teach_authorization: Optional[Any] = None,
        before_capture: Optional[Callable[[Any], None]] = None,
    ) -> None:
        from openadapt_flow.record_sor import load_observer

        if before_capture is not None and not callable(before_capture):
            raise TypeError("before_capture must be callable")
        self.before_capture = before_capture
        self.surface: Optional[Any] = None
        #: The deployment file the surface comes from. Its credentials are read
        #: from it on every load and never copied into the task spec.
        self.surface_config = (
            Path(surface_config).resolve() if surface_config is not None else None
        )
        if self.surface_config is not None:
            from openadapt_flow.deployment import load_deployment

            surface = load_deployment(
                self.surface_config, allow_unresolved=True
            ).backend.model_dump(mode="json", exclude_none=True)
        if surface is not None:
            # A deployment ``backend:`` section for a native or remote app.
            # Only an agent that drives the surface harness can record it
            # (record() checks); the program runs there like any JIT program.
            self.surface = SurfaceApp(surface, open_backend=open_backend).backend
            url = None
        else:
            check_target(url or "", backend)

        reserved = sorted(set(params) & {"reset", "task_dir"})
        if reserved:
            raise ValueError(f"parameter names {reserved} are reserved")
        placeholders = set(_PLACEHOLDER_RE.findall(prompt))
        if placeholders != set(params):
            raise ValueError(
                f"the prompt's placeholders {sorted(placeholders)} must be the "
                f"parameters {sorted(params)}"
            )
        if not [s for s in on_screen if str(s).strip()]:
            raise ValueError(
                "on_screen must name the record's identity as shown on screen "
                "(for example a name and an MRN); a save with nothing to check "
                "is refused"
            )
        if not expect:
            raise ValueError(
                "expect must name at least one field of the record the task "
                "writes (for example its patient id)"
            )
        self.task = TaskSignature(
            task_id or _slug(prompt), prompt, {name: str for name in params}
        )
        self.url = url
        self.open_backend = open_backend
        self.verify_path = Path(verify).resolve()
        self.expect = {str(k): str(v) for k, v in expect.items()}
        self.on_screen = [str(s) for s in on_screen if str(s).strip()]
        self.policy = policy
        self.cache_dir = Path(cache_dir).resolve()
        self.key_dir = Path(key_dir).resolve() if key_dir is not None else None
        self.user_reset = reset
        self.headless = headless
        self.on_warning = on_warning
        self.model_key = model_key
        self.observer, self.verifier_section = load_observer(
            self.verify_path, for_run1=True
        )
        #: Run 1's teach scope (see :meth:`teach_scope`): more app origins,
        #: more text the agent may type, and the app's write adapter.
        self.allow_origins = [str(o) for o in allow_origins]
        self.constants = [str(c) for c in constants if str(c)]
        self.write_adapter = write_adapter
        #: A person's signed teach authorization
        #: (:class:`~openadapt_flow.teach_authorization.TeachAuthority`). Run 1
        #: is scoped by it (the flags may only narrow it); without one the
        #: draft is refused at admission.
        self.teach_authorization = teach_authorization
        self._baseline: Optional[list[dict[str, Any]]] = None
        self._pending: Optional[tuple[Any, dict[str, str], Path]] = None
        self._receipt_baseline: Optional[Path] = None

    # -- layout ------------------------------------------------------------------

    @property
    def dir(self) -> Path:
        return self.cache_dir / self.task.key

    @property
    def out_dir(self) -> Path:
        return self.dir / OUT_DIR

    @property
    def backend_kind(self) -> str:
        """``web``, or the surface kind (``windows``, ``macos``, ``linux``,
        ``rdp``, ``citrix``)."""

        return SurfaceApp(self.surface).kind if self.surface is not None else "web"

    def _app(self) -> Any:
        if self.surface is not None:
            return SurfaceApp(
                self.surface,
                record_reader=lambda: self.observer.system_of_record,
                reset=self._on_reset,
                open_backend=self.open_backend,
            )
        assert self.url is not None
        return WebApp(
            url=self.url,
            record_reader=lambda: self.observer.system_of_record,
            reset=self._on_reset,
            headless=self.headless,
        )

    def _jit(self, agent: Any = None) -> CompiledAgent:
        jit = compile_agent(
            agent,
            task=self.task,
            app=self._app(),
            verifier=self.observer.verifier,
            policy=self.policy,
            cache_dir=self.cache_dir,
            dialect=None if agent is not None else "generic",
            model_key=self.model_key,
            key_dir=self.key_dir,
            on_warning=self.on_warning,
            # A signed authorization is the whole scope: the person who
            # signed it named the origins, record, fields and typeable text.
            teach_scope=None
            if self.teach_authorization is not None
            else self.teach_scope,
            teach_authorization=self.teach_authorization,
            on_screen=self.on_screen,
            before_capture=self.before_capture,
            withhold_credentials=True,
        )

        # Resolve only the fixed task-local promoted-repair pointer.
        # The property revalidates it on every access, including each run.
        jit._use_skill_repair = True
        return jit

    def teach_scope(self, params: Mapping[str, Any]) -> Any:
        """What run 1 may do, from what this task declares before the agent
        reads a page: the app's origin, the record (``expect``), the inputs
        and the record's identity on screen (``on_screen``).

        Typed text must be one of those values, the browser reaches only the
        declared origins, a write is read before it is sent when there is a
        write adapter, and the system of record is read back after the run
        (see ``docs/THREAT_MODEL.md``).
        """

        from openadapt_flow.teach_scope import TeachScope

        origins = [*([self.url] if self.url else []), *self.allow_origins]
        return TeachScope.for_task(
            self.task.task_id,
            origins=origins,
            record=self.expect,
            inputs={k: v for k, v in params.items() if v is not None},
            constants=[*self.on_screen, *self.constants],
            write_adapter=self.write_adapter,
        )

    def _on_reset(self) -> None:
        """Called by the JIT before every capture, canary and run, just
        before the browser opens: the baseline read for this run."""

        from openadapt_flow.verify_run import capture_baseline

        if self.user_reset is not None:
            self.user_reset()
        self._baseline = self.observer.system_of_record
        self._receipt_baseline = None
        if self._pending is not None:
            cfg, values, path = self._pending
            capture_baseline(cfg, values, path)
            self._receipt_baseline = path

    def _secret_params(self) -> frozenset[str]:
        """The task inputs the program withholds as secret parameters.

        A sign-in found in run 1 (a password field and the username paired
        with it) makes its inputs secret: the bundle types them from
        ``OPENADAPT_FLOW_SECRET_<NAME>`` and stores no value.
        """

        return withheld_params(self._jit().bundle_dir) & frozenset(self.task.params)

    def _public_params(self) -> list[str]:
        """The task's parameters that are not secret, sorted."""

        return sorted(set(self.task.params) - self._secret_params())

    def save_spec(self) -> Path:
        return _write_json(
            self.dir / SPEC_FILE,
            {
                "schema": SPEC_SCHEMA,
                "task": {
                    "task_id": self.task.task_id,
                    "instruction": self.task.instruction,
                    "params": sorted(self.task.params),
                    "key": self.task.key,
                },
                "url": self.url,
                "surface": (
                    self.surface.model_dump(
                        mode="json",
                        exclude_none=True,
                        exclude=set(_SURFACE_SECRETS),
                    )
                    if self.surface is not None
                    else None
                ),
                "surface_config": (
                    str(self.surface_config) if self.surface_config else None
                ),
                "verify": str(self.verify_path),
                "expect": self.expect,
                "on_screen": self.on_screen,
                "policy": self.policy,
                "cache_dir": str(self.cache_dir),
                "key_dir": str(self.key_dir) if self.key_dir else None,
                "headless": self.headless,
                "allow_origins": self.allow_origins,
                "constants": self.constants,
            },
        )

    @classmethod
    def load(
        cls,
        task_dir: Union[str, Path],
        *,
        reset: Optional[Callable[[], None]] = None,
        open_backend: Optional[Callable[[Any], Any]] = None,
        before_capture: Optional[Callable[[Any], None]] = None,
    ) -> "FirstRunCompiler":
        spec = json.loads((Path(task_dir) / SPEC_FILE).read_text(encoding="utf-8"))
        if spec.get("schema") != SPEC_SCHEMA:
            raise ValueError(f"{task_dir} is not a compiled agent task")
        task = spec["task"]
        return cls(
            task["instruction"],
            params=task["params"],
            url=spec.get("url"),
            surface=None if spec.get("surface_config") else spec.get("surface"),
            surface_config=spec.get("surface_config"),
            open_backend=open_backend,
            before_capture=before_capture,
            verify=spec["verify"],
            expect=spec["expect"],
            on_screen=spec["on_screen"],
            task_id=task["task_id"],
            policy=spec["policy"],
            cache_dir=spec["cache_dir"],
            key_dir=spec.get("key_dir"),
            reset=reset,
            headless=bool(spec.get("headless", True)),
            allow_origins=spec.get("allow_origins") or (),
            constants=spec.get("constants") or (),
        )

    # -- step 1: run 1 and its record check --------------------------------------

    def record(
        self,
        agent: Any,
        params: Mapping[str, Any],
        *,
        hold: Optional[Callable[[GateRequest], bool]] = None,
        principal_id: Optional[str] = None,
    ) -> CompileResult:
        """Run 1: the agent does the task in the harness; Flow records it.

        ``principal_id`` is the identity the recording is signed with (the
        registered agent, when it will admit under a policy). Default: the
        agent's own.
        """

        if self.surface is not None and not getattr(agent, "drives_surfaces", False):
            raise UnsupportedTarget(
                f"this agent reads a web page's DOM; the {self.backend_kind!r} "
                "app needs an agent that drives the surface harness (the MCP "
                "teach tools do). Nothing ran."
            )
        self.save_spec()
        jit = self._jit()
        values = self.task.validate(params)
        if jit.admitted or jit.candidate() is not None:
            raise lifecycle.AdmissionError(
                "this task already has a draft or an admitted program; run 1 runs "
                "only once (reject the draft to record again)"
            )
        # A new run 1 makes a new draft: checks a person confirmed for an
        # earlier draft must not carry over to it.
        for stale in (
            AGENT_READS_FILE,
            RUN1_VALUES_FILE,
            PROPOSED_FILE,
            CONFIRMED_FILE,
            CHECKS_FILE,
            "admission.json",
            "emitted.json",
        ):
            (self.out_dir / stale).unlink(missing_ok=True)
        attempt = self.dir / "attempts" / _stamp()
        harnessed = _HarnessedAgent(
            agent,
            metadata_url=self.url,
            gate=SaveGate(self.on_screen, hold),
            # The record identity and the inputs reach the model only as
            # typed placeholders; the gate and read-back check the values.
            keep=[*self.expect.values()],
            bindings=task_bindings(identity=self.on_screen, params=values),
            evidence_dir=attempt / "gates",
            principal_id=principal_id or getattr(agent, "principal_id", None),
            # Every save in run 1 is read back from the system of record and
            # compared with the read taken when run 1 started.
            readback=record_readback(
                lambda: self.observer.system_of_record,
                self.expect,
                lambda: self._baseline,
                values=values,
            ),
        )
        jit.agent = harnessed
        jit.dialect = harnessed.dialect
        self._baseline = None
        started = time.monotonic()
        result: JitResult = jit.run(**params)
        seconds = time.monotonic() - started
        after = self.observer.system_of_record
        # A sign-in value the recording withheld (a password, and the username
        # paired with it) is never saved in the record and never kept here:
        # not in run 1's value digests, the record check or the proposal.
        withheld = self._secret_params()
        public = {k: v for k, v in values.items() if k not in withheld}
        if jit.candidate() is not None:
            # Only a draft is ever admitted against these digests. A refused or
            # failed capture has no bundle to say which inputs were secret, so
            # it keeps no digest of any input.
            _write_run1_values(self.out_dir / RUN1_VALUES_FILE, public)
        harness = harnessed.harness
        run1: dict[str, Any] = {
            "attempt": str(attempt),
            "jit_status": result.status,
            "seconds": round(seconds, 3),
            "agent": harnessed.ledger.to_dict() if harnessed.ledger else None,
            "harness": harness.stats.to_dict() if harness else None,
            "gates": harness.gate_log if harness else [],
            "readbacks": [
                {k: v for k, v in r.items() if k != "at"}
                for r in (harness.readback_log if harness else [])
            ],
            "agent_error": harnessed.error,
            "network_metadata": harnessed.network_metadata,
        }
        trace_data: Optional[dict[str, Any]] = None
        trace = getattr(agent, "last_trace", None)
        if trace is not None:
            # Code as action: the structured steps and what the agent read.
            data: dict[str, Any] = trace.to_dict()
            trace_data = data
            _write_json(attempt / TRACE_FILE, data)
            run1["code_action"] = data["summary"]
        _write_json(attempt / "run1.json", run1)

        def done(status: str, detail: Optional[str], **kw: Any) -> CompileResult:
            out = CompileResult(
                status=status,
                dir=self.dir,
                task_key=self.task.key,
                detail=detail,
                run1=run1,
                **kw,
            )
            _write_json(attempt / "result.json", out.to_dict())
            return out

        if harness is not None and harness.refusal is not None:
            decision = (harness.gate_log[-1] if harness.gate_log else {}).get(
                "decision", "refused_wrong_record"
            )
            status = (
                "refused_by_hold"
                if decision == "refused_by_hold"
                else "refused_wrong_record"
            )
            stops = [r["outcome"] for r in harness.readback_log]
            if any(o in ("wrong_record", "duplicate") for o in stops):
                status = "readback_wrong_record"
            elif any(o in ("landed_late", "unreadable") for o in stops):
                status = "readback_refused"
            if jit.candidate() is not None:
                # An agent that caught the refusal and went on still made a
                # draft; it must never be admitted.
                self._set_aside(jit, status, [harness.refusal])
            return done(status, harness.refusal)
        if result.status != lifecycle_status_draft():
            return done(result.status, result.detail)
        check = check_run_record(
            self._baseline, after, expect=self.expect, values=public
        )
        run1["record_check"] = check.to_dict()
        _write_json(attempt / "run1.json", run1)
        if not check.passed:
            kept = self._set_aside(jit, "record_check_failed", check.reasons)
            return done(
                "record_check_failed",
                "; ".join(check.reasons) + f" (draft set aside at {kept})",
                record_check=check.to_dict(),
            )
        proposed = self._propose(self._baseline or [], after or [], public)
        if trace_data is not None:
            run1["code_action"]["program"] = self._check_trace(jit, trace_data)
            _write_json(attempt / "run1.json", run1)
            _write_json(
                self.out_dir / AGENT_READS_FILE,
                {
                    "identity_read_before_commit": run1["code_action"][
                        "identity_read_before_commit"
                    ],
                    "read_back_after_commit": run1["code_action"][
                        "read_back_after_commit"
                    ],
                    "program": run1["code_action"]["program"],
                },
            )
        return done(
            "draft",
            "run 1 passed its record check; a person confirms the proposed checks",
            record_check=check.to_dict(),
            proposed_checks=proposed,
        )

    @staticmethod
    def _check_trace(jit: CompiledAgent, trace: Mapping[str, Any]) -> dict[str, Any]:
        """Whether the draft program carries the locator of every element
        the agent acted on by structure."""

        from openadapt_flow.compile_agent.code_action import (
            check_trace_against_ir,
            distilled_events,
        )
        from openadapt_flow.ir import Workflow

        try:
            workflow = Workflow.load(jit.bundle_dir)
        except Exception as exc:  # noqa: BLE001 - reported, never admitted on
            return {"passed": False, "error": f"{type(exc).__name__}: {exc}"}
        recording = (jit.candidate() or {}).get("compiled_recording")
        return check_trace_against_ir(
            trace,
            workflow,
            distilled=distilled_events(Path(recording) if recording else None),
        )

    def _set_aside(self, jit: CompiledAgent, status: str, reasons: list[str]) -> Path:
        program = jit.program_dir
        _write_json(program / "refused.json", {"status": status, "reasons": reasons})
        kept = self.dir / f"refused-{status}-{_stamp()}"
        program.rename(kept)
        return kept

    def _propose(
        self,
        before: list[dict[str, Any]],
        after: list[dict[str, Any]],
        values: Mapping[str, str],
    ) -> Path:
        from openadapt_flow.record_sor import (
            _write_private,
            diff_snapshots,
            propose_effects,
            render_contract,
        )

        proposal = propose_effects(
            diff_snapshots(before, after), values, record_fields=self.expect
        )
        path = self.out_dir / PROPOSED_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_private(path, render_contract(self.verifier_section, proposal.effects))
        return path

    def proposed(self) -> dict[str, Any]:
        """The proposed checks a person reviews: each effect's kind and the
        fields it matches, with parameters named and literals shown."""

        import yaml

        doc = yaml.safe_load((self.out_dir / PROPOSED_FILE).read_text(encoding="utf-8"))
        effects = doc.get("effects") or []
        extra: dict[str, Any] = {}
        verifier = doc.get("verifier")
        if isinstance(verifier, dict) and verifier != self.verifier_section:
            # Built from other reads than the task's verifier: show them.
            surfaces = verifier.get("surfaces")
            extra["reads"] = (
                sorted(surfaces)
                if isinstance(surfaces, dict)
                else [str(verifier.get("kind"))]
            )
        reads = self.out_dir / AGENT_READS_FILE
        if reads.is_file():
            # What a code-as-action agent read: the identity before the save,
            # and its inputs read back after it. Evidence for the person.
            extra["agent_read"] = json.loads(reads.read_text(encoding="utf-8"))
        return {
            **extra,
            "file": str(self.out_dir / PROPOSED_FILE),
            # Confirming the checks also confirms these as the parameters.
            "params": self._public_params(),
            # Sign-in values the program types from a secret, never stores.
            "secret_params": sorted(self._secret_params()),
            "effects": [
                {
                    "kind": e.get("kind"),
                    "match": {
                        k: (
                            f"{{param: {v['param']}}}"
                            if "param" in v
                            else v.get("literal")
                        )
                        for k, v in (e.get("match") or {}).items()
                    },
                    **(
                        {"expected_count": e["expected_count"]}
                        if "expected_count" in e
                        else {}
                    ),
                    **(
                        {
                            "idempotency_key": (
                                f"{{param: {e['idempotency_key']['param']}}}"
                                if isinstance(e.get("idempotency_key"), dict)
                                and "param" in e["idempotency_key"]
                                else (e.get("idempotency_key") or {}).get("literal")
                            )
                        }
                        if e.get("idempotency_key")
                        else {}
                    ),
                    **(
                        {
                            "composite_key": {
                                k: (
                                    f"{{param: {v['param']}}}"
                                    if "param" in v
                                    else v.get("literal")
                                )
                                for k, v in (e.get("composite_key") or {}).items()
                            }
                        }
                        if e.get("composite_key")
                        else {}
                    ),
                }
                for e in effects
            ],
        }

    # -- step 2: a person confirms the checks and the parameters ------------------

    def confirm_checks(
        self, *, principal_id: str, drop_fields: Sequence[str] = ()
    ) -> Path:
        """A person confirms the proposed record checks.

        ``drop_fields`` are match fields to leave out (values that change on
        every save). A field the task's ``expect`` names can't be dropped.
        The result is the program's ``verify.yaml``. The same person confirms
        the task's parameters, which recompiles the draft with them.

        Raises:
            AdmissionError: not a person, or the identity that recorded.
            ValueError: the checks would no longer pin the record or an input.
        """

        import yaml

        from openadapt_flow.record_sor import _write_private
        from openadapt_flow.runtime.effects.effect import DEFAULT_IDEMPOTENCY_KEY_FIELD
        from openadapt_flow.verify_run import (
            new_record_probe,
            parse_verify_config,
            sha256_tagged,
        )

        jit = self._jit()
        name = lifecycle.check_principal(
            principal_id, jit.program_dir, key_dir=self.key_dir
        )
        pinned = sorted(set(drop_fields) & set(self.expect))
        if pinned:
            raise ValueError(f"{pinned} identify the record; they can't be dropped")
        proposed_path = self.out_dir / PROPOSED_FILE
        doc = yaml.safe_load(proposed_path.read_text(encoding="utf-8"))
        effects = []
        for effect in doc.get("effects") or []:
            effect = dict(effect)
            effect.pop("needs_operator_confirmation", None)
            effect["match"] = {
                k: v
                for k, v in (effect.get("match") or {}).items()
                if k not in drop_fields
            }
            if effect.get("composite_key"):
                effect["composite_key"] = {
                    k: v
                    for k, v in (effect.get("composite_key") or {}).items()
                    if k not in drop_fields
                }
                if not effect["composite_key"]:
                    effect.pop("composite_key", None)
            key_field = effect.get("key_field") or DEFAULT_IDEMPOTENCY_KEY_FIELD
            idem = effect.get("idempotency_key")
            idem_param = None
            if isinstance(idem, dict):
                idem_param = idem.get("param")
            elif (
                isinstance(idem, str)
                and idem.startswith("{param:")
                and idem.endswith("}")
            ):
                idem_param = idem[7:-1].strip()
            elif hasattr(idem, "param"):
                idem_param = getattr(idem, "param", None)
            if (
                key_field in drop_fields
                or "key" in drop_fields
                or (idem_param and idem_param in drop_fields)
            ):
                effect.pop("idempotency_key", None)
                effect.pop("key_field", None)
            if _claims_new_record(effect, count_new_only=False):
                # A check routed to one read (scaffold-verifier's
                # ``surface=<name>|...``) keeps its route.
                route = str(effect.get("probe") or "")
                route = (
                    route.split("|", 1)[0] + "|"
                    if route.startswith(_SURFACE_ROUTE)
                    else ""
                )
                effect["probe"] = route + new_record_probe(effect["match"], name)
            effects.append(effect)
        # One effect claims the new record. A check built from several reads
        # (scaffold-verifier's) claims it once per read, routed to that read;
        # then every claim must pin the record and read back every input.
        # Other effects may only say that nothing else was added, changed or
        # removed (expected_count 0).
        written = [e for e in effects if _claims_new_record(e)]
        routes = [str(e.get("probe") or "").split("|", 1)[0] for e in written]
        if not written or (
            len(written) > 1
            and (
                len(set(routes)) != len(routes)
                or not all(r.startswith(_SURFACE_ROUTE) for r in routes)
            )
        ):
            raise ValueError("the checks must claim exactly one new record")
        for claim in written:
            if int(claim.get("expected_count", 1)) != 1:
                raise ValueError("the checks must claim exactly one new record")
            match = claim["match"]
            for key, wanted in self.expect.items():
                if (match.get(key) or {}).get("literal") != wanted:
                    raise ValueError(f"the check does not pin {key!r} to {wanted!r}")
            bound = {v.get("param") for v in match.values() if isinstance(v, dict)}
            unbound = sorted(set(self._public_params()) - bound)
            if unbound:
                raise ValueError(f"no check reads back input(s) {unbound}")
        # A check built from other reads than the task's verifier (for
        # example scaffold-verifier's) carries them; the person confirms both.
        verifier = doc.get("verifier")
        config = {
            "schema_version": "openadapt.verify/v1",
            "verifier": verifier
            if isinstance(verifier, dict)
            else self.verifier_section,
            "effects": effects,
        }
        parse_verify_config(config, source="confirmed checks")
        if self._public_params():
            jit.confirm_params(
                principal_id=name, accept_params=self._public_params(), confirm="ok"
            )
        path = self.out_dir / CONFIRMED_FILE
        _write_private(
            path,
            f"# Confirmed by {name} at {_now()} from {PROPOSED_FILE}.\n"
            + yaml.safe_dump(config, sort_keys=False, allow_unicode=True),
        )
        _write_json(
            self.out_dir / CHECKS_FILE,
            {
                "confirmed_by": name,
                "confirmed_at": _now(),
                "proposed_sha256": hashlib.sha256(
                    proposed_path.read_bytes()
                ).hexdigest(),
                "contract_sha256": sha256_tagged(config),
                "dropped_fields": sorted(drop_fields),
                "params_confirmed": self._public_params(),
            },
        )
        lifecycle._event(jit.program_dir, "record_checks_confirmed", principal_id=name)
        return path

    # -- step 3: admission ----------------------------------------------------------

    def _confirmed_config(self) -> Any:
        from openadapt_flow.verify_run import load_verify_config

        path = self.out_dir / CONFIRMED_FILE
        if not path.is_file():
            raise lifecycle.AdmissionError("confirm the record checks first")
        return load_verify_config(path)

    def _governed(
        self,
        kind: str,
        values: dict[str, str],
        run: Callable[[], JitResult],
    ) -> tuple[JitResult, Optional[dict[str, Any]], Optional[Path]]:
        """Run ``run`` with a verify-run baseline taken at its reset, then
        judge the confirmed checks against the system of record."""

        from openadapt_flow import __version__
        from openadapt_flow.request_binding import current_request_context
        from openadapt_flow.verify_run import verify_run, write_result

        cfg = self._confirmed_config()
        work = self.dir / "receipts" / f"{kind}-{_stamp()}"
        work.mkdir(parents=True, exist_ok=True)
        self._pending = (cfg, values, work / "baseline.json")
        self._receipt_baseline = None
        try:
            result = run()
        finally:
            self._pending = None
        if self._receipt_baseline is None:
            return result, None, None
        receipt = verify_run(
            cfg,
            params=values,
            run_record={
                "executor_kind": "flow_replay",
                "executor_id": self.task.key,
                "executor_build": {"openadapt-flow": __version__},
            },
            authorization_ref=f"compile-agent:{self.task.key}:{kind}",
            baseline_path=self._receipt_baseline,
            # A canary is a distinct operation, even during first admission.
            # Never relabel its receipt as the outer request's effect.
            request_context=current_request_context() if kind == "run" else None,
        )
        return result, receipt, write_result(receipt, work)

    def admit(
        self,
        *,
        admitter: Any = None,
        person: Optional[str] = None,
        review: Optional[Callable[[str, dict[str, Any]], bool]] = None,
        canary_params: Optional[Sequence[Mapping[str, Any]]] = None,
        unique_canaries: bool = False,
    ) -> CompileResult:
        """Canary the draft, then admit it.

        ``admitter`` is a registered :class:`~openadapt_flow.jit.authority.Principal`:
        an admitter key, or an agent under a signed admission policy (which
        needs ``min_clean_canaries`` canaries). Without one, ``person`` admits
        at an interactive terminal: ``review`` shows them the steps and the
        parameters (``"review"``), then the canary results (``"admit"``), and
        returns True only when they confirm each.

        ``canary_params`` are the values each canary saves, one distinct
        mapping per canary. A canary is a real save on the record the
        task names, so the operator chooses values that are safe there.

        Each canary also gets a verify-run receipt against the confirmed
        checks; a canary passes only when both end VERIFIED.

        ``unique_canaries``: when a record already in the system of record
        matches what a canary would save (an earlier attempt's or an earlier
        wrap's canary), a short random suffix goes on one text input of that
        canary (see :func:`_canary_stamp_param`), so the record check doesn't
        find two matching records. The check still wants exactly one. With
        no such record the values are saved as given. The values given are
        checked against run 1's before any suffix is added.
        """

        jit = self._jit()
        self._confirmed_config()
        if admitter is None and person is None:
            return self._result(
                "draft",
                "no admitter: pass a registered key or agent principal, or a person "
                "at a terminal",
            )
        rows = [dict(row) for row in canary_params or []]
        if not rows:
            return self._result(
                "draft",
                "pass canary values: each canary saves them on the record "
                f"{self.expect}, so choose values that are safe to write there",
            )
        repeated = _repeats_run1(self.out_dir / RUN1_VALUES_FILE, self.task, rows)
        if repeated is not None:
            return self._result("draft", repeated)
        if admitter is not None:
            policy = getattr(admitter, "policy", None)
            count = policy.policy.min_clean_canaries if policy is not None else 1
        else:
            if review is None:
                return self._result(
                    "draft",
                    f"{person} reviews the steps at a terminal: openadapt-flow jit "
                    f"review {self.dir}, then pass review= to show them here",
                )
            status = jit.status()
            shown = {
                "steps": status["steps"],
                "params": self._public_params(),
                "secret_params": sorted(self._secret_params()),
            }
            if not review("review", shown):
                return self._result("draft", f"{person} did not confirm the review")
            jit.review(
                principal_id=str(person),
                reviewed_steps=[s["id"] for s in status["steps"]],
                confirm="ok",
            )
            count = 1
        duplicate_rows = _duplicate_canary_rows(self.task, rows, count)
        if duplicate_rows is not None:
            return self._result("draft", duplicate_rows)
        canaries: list[dict[str, Any]] = []
        for i in range(count):
            params = (
                rows[i]
                if getattr(self.task, "params", None)
                else rows[min(i, len(rows) - 1)]
            )
            stamp: Optional[dict[str, str]] = None
            if unique_canaries and _canary_would_collide(
                self.out_dir / CONFIRMED_FILE,
                self.observer.system_of_record,
                params,
            ):
                name = _canary_stamp_param(
                    self.out_dir / CONFIRMED_FILE, self._public_params(), params
                )
                if name is not None:
                    suffix = "oa" + secrets.token_hex(3)
                    params = {**params, name: f"{params[name]} {suffix}"}
                    stamp = {"param": name, "suffix": suffix}
            values = self.task.validate(params)
            try:
                result, receipt, path = self._governed(
                    f"canary-{i + 1}",
                    values,
                    functools.partial(
                        jit.canary_params,
                        params,
                        principal_id=admitter if admitter is not None else person,
                    ),
                )
            except lifecycle.AdmissionError as exc:
                # Outside the agent's policy: the JIT queued it for a person.
                return self._result(
                    "needs_person", str(exc), admission={"canaries": canaries}
                )
            outcome = _receipt_outcome(receipt)
            entry: dict[str, Any] = {
                "status": result.status,
                "model_calls": result.model_calls,
                "receipt_outcome": outcome,
                "receipt": str(path) if path else None,
                "halt_reason": result.halt_reason,
            }
            if stamp is not None:
                # Which input got the suffix, so the person can find the
                # canary's record in the app. Never a value.
                entry["stamp"] = stamp
            canaries.append(entry)
            if result.status != "VERIFIED" or outcome != "VERIFIED":
                return self._result(
                    "canary_failed",
                    result.halt_reason or result.detail or f"receipt {outcome}",
                    admission={"canaries": canaries},
                )
        if admitter is not None:
            out = jit.admit_with_key(admitter)
            if out["outcome"] != "admitted":
                return self._result(
                    "needs_person",
                    "; ".join(out.get("reasons") or []),
                    admission={"canaries": canaries, **out},
                )
            manifest = out["manifest"]
        else:
            assert review is not None
            if not review("admit", {"canaries": canaries}):
                return self._result(
                    "draft",
                    f"{person} did not admit the program",
                    admission={"canaries": canaries},
                )
            manifest = jit.admit(principal_id=str(person), confirm="ok")
        admission = {
            "canaries": canaries,
            "admitted_by": manifest.get("admitted_by_principal_id"),
            "mode": manifest.get("admission_mode"),
            "digest": manifest.get("digest"),
            "policy_id": manifest.get("policy_id"),
        }
        _write_json(self.out_dir / "admission.json", admission)
        return self._result("admitted", None, admission=admission)

    def _result(self, status: str, detail: Optional[str], **kw: Any) -> CompileResult:
        confirmed = self.out_dir / CONFIRMED_FILE
        return CompileResult(
            status=status,
            dir=self.dir,
            task_key=self.task.key,
            detail=detail,
            proposed_checks=self.out_dir / PROPOSED_FILE,
            confirmed_checks=confirmed if confirmed.is_file() else None,
            **kw,
        )

    # -- step 4: emit -------------------------------------------------------------

    def cli_line(self) -> str:
        flags = " ".join(
            f"--param {name}=<{name}>" for name in sorted(self.task.params)
        )
        line = f"openadapt-flow compile-agent run {self.dir}"
        return f"{line} {flags}".rstrip()

    def require_credential_withholding(self) -> None:
        """Verify capture privacy before exposing any protected cached artifact."""
        jit = self._jit()
        lifecycle.require_credential_withholding(
            jit.program_dir, bundle_dir=jit.bundle_dir, key_dir=jit.key_dir
        )

    def emit(self) -> dict[str, Any]:
        """Write the Agent Skill, the MCP server, and the CLI line."""

        from openadapt_flow.compile_agent.emit import emit_mcp, emit_skill_for

        jit = self._jit()
        if not jit.admitted:
            raise lifecycle.AdmissionError("emit an admitted program only")
        self.require_credential_withholding()
        cli = self.cli_line()
        skill = emit_skill_for(jit.bundle_dir, self.out_dir / "skill", cli)
        mcp = emit_mcp(self, self.out_dir / "mcp" / "server.py")
        emitted = {"skill": str(skill), "mcp_server": str(mcp), "cli": cli}
        _write_json(self.out_dir / "emitted.json", emitted)
        return emitted

    def server_needs_reemit(self) -> bool:
        """True when the emitted mcp/server.py predates the current template."""
        server = self.out_dir / "mcp" / "server.py"
        if not server.is_file():
            return True
        try:
            source = server.read_text(encoding="utf-8")
            # #2154 added the request binding; the tool must also run the
            # program off the server's event loop (run_compiled_tool).
            return (
                "mcp_request_scope" not in source or "run_compiled_tool" not in source
            )
        except OSError:
            return True

    # -- every later run -------------------------------------------------------------

    def run(self, /, **params: Any) -> ReplayResult:
        """Run the admitted program: no model calls, every save read back,
        and a verify-run receipt against the confirmed checks."""

        jit = self._jit()
        values = self.task.validate(params)
        started = time.monotonic()
        if not jit.admitted:
            return ReplayResult(
                status="not_admitted",
                verified=False,
                model_calls=None,
                seconds=0.0,
                run_dir=None,
                detail="this task has no admitted program; compile an agent run first",
            )
        self.require_credential_withholding()
        result, receipt, path = self._governed("run", values, lambda: jit.run(**params))
        outcome = _receipt_outcome(receipt)
        verified = result.status == "VERIFIED" and outcome == "VERIFIED"
        status = result.status
        if result.status == "VERIFIED" and outcome != "VERIFIED":
            status = "RECEIPT_NOT_VERIFIED"
        return ReplayResult(
            status=status,
            verified=verified,
            model_calls=result.model_calls,
            seconds=round(time.monotonic() - started, 3),
            run_dir=result.run_dir,
            receipt_outcome=outcome,
            receipt=path,
            halt_reason=result.halt_reason,
            detail=result.detail,
            inbox_item=result.inbox_item,
        )


def withheld_params(bundle_dir: Path) -> frozenset[str]:
    """A bundle's secret parameters, or none when it can't be read."""

    from openadapt_flow.ir import Workflow

    if not (Path(bundle_dir) / "workflow.json").is_file():
        return frozenset()
    try:
        return frozenset(Workflow.load(Path(bundle_dir)).secret_params)
    except Exception:  # noqa: BLE001 - an unreadable draft withholds nothing new
        return frozenset()


def _receipt_outcome(receipt: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The verify-run receipt's outcome, upper-cased like run outcomes."""

    outcome = ((receipt or {}).get("receipt") or {}).get("outcome")
    return str(outcome).upper() if outcome else None


def lifecycle_status_draft() -> str:
    from openadapt_flow.jit.compile_agent import NEEDS_HUMAN_ADMIT

    return NEEDS_HUMAN_ADMIT


def _confirmer(confirm: PersonOrCallback, compiler: FirstRunCompiler) -> Optional[str]:
    if confirm is None or isinstance(confirm, str):
        return confirm
    return confirm(compiler.proposed())


def _value_digest(salt: str, name: str, value: Any) -> str:
    payload = json.dumps([salt, name, str(value)], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _write_run1_values(path: Path, values: Mapping[str, Any]) -> None:
    salt = uuid.uuid4().hex
    _write_json(
        path,
        {
            "salt": salt,
            "digests": {
                name: _value_digest(salt, name, value)
                for name, value in sorted(values.items())
            },
        },
    )


def _repeats_run1(
    path: Path, task: Any, rows: Sequence[Mapping[str, Any]]
) -> Optional[str]:
    """Why these canary rows can't prove the program, or None when they can.

    A canary with run 1's values passes even when the program types the
    demonstrated text as a constant, so it proves nothing about parameters.
    Every parameter in every row must differ from run 1's value.
    """

    if not getattr(task, "params", None):
        return None
    if not path.is_file():
        return (
            "run 1's input digests are missing, so canary values can't be "
            "checked against run 1's; record run 1 again"
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    salt, digests = data.get("salt"), data.get("digests") or {}
    if not isinstance(salt, str) or not isinstance(digests, dict):
        return "run 1's input digests are unreadable; record run 1 again"
    for number, row in enumerate(rows, start=1):
        values = task.validate(row)
        same = sorted(
            name
            for name, value in values.items()
            if name in digests and digests[name] == _value_digest(salt, name, value)
        )
        if same:
            return (
                f"canary {number} uses run 1's value for {', '.join(same)}; a "
                "canary with run 1's values passes even when the program types "
                "the demonstrated text, so choose different values"
            )
    return None


def _duplicate_canary_rows(
    task: Any, rows: Sequence[Mapping[str, Any]], count: int
) -> Optional[str]:
    """Why multi-canary rows fail distinctness, or None when they are distinct."""

    if count <= 1 or not getattr(task, "params", None):
        return None
    if len(rows) < count:
        return (
            f"pass at least {count} distinct canary value rows (received "
            f"{len(rows)}); reusing a canary row does not prove the program "
            "handles distinct inputs"
        )
    seen: dict[str, int] = {}
    for number, row in enumerate(rows[:count], start=1):
        validated = task.validate(row)
        key = json.dumps(validated, sort_keys=True, default=str)
        if key in seen:
            return (
                f"canary {number} repeats canary {seen[key]}'s values; choose "
                "distinct values for each canary"
            )
        seen[key] = number
    return None


def _canary_would_collide(
    confirmed: Path,
    records: Optional[Sequence[Mapping[str, Any]]],
    row: Mapping[str, Any],
) -> bool:
    """Whether a record already there could match what this canary saves.

    Compares each new-record claim's match with every record: a literal with
    the record's field, an input with the canary's value, ignoring case and
    repeated spaces, and a stored number with decimal text by value as the
    SQL record check does. Anything it can't judge counts as a possible match
    (no read, a claim routed to another read, an input the checks read as a
    code or a typed value), so the canary then gets its suffix.
    """

    import yaml

    if records is None:
        return True
    try:
        doc = yaml.safe_load(confirmed.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return True
    claims = [
        effect
        for effect in doc.get("effects") or []
        if isinstance(effect, dict) and _claims_new_record(effect, count_new_only=False)
    ]
    if not claims:
        return True

    def text(value: Any) -> str:
        return " ".join(str(value).split()).casefold()

    def same(stored: Any, wanted: Any) -> bool:
        if isinstance(wanted, dict):
            if isinstance(wanted.get("param"), str):
                keys = {k for k, v in wanted.items() if v is not None}
                value = row.get(wanted["param"])
                if not keys <= _STAMPABLE_BINDING_KEYS or value is None:
                    return True
                wanted = value
            elif "literal" in wanted:
                wanted = wanted["literal"]
            else:
                return True
        if stored is None or wanted is None:
            return stored is None and wanted is None
        # A SQL read compares a stored number with decimal text by value
        # (the verifier's text_numbers), so a stored 2 matches "2.00".
        if number_matches(stored, str(wanted), text_numbers=True):
            return True
        return text(stored) == text(wanted)

    for claim in claims:
        if str(claim.get("probe") or "").startswith(_SURFACE_ROUTE):
            return True
        match = claim.get("match") or {}
        if not isinstance(match, dict) or not match:
            return True
        for record in records:
            if all(same(record.get(field), want) for field, want in match.items()):
                return True
    return False


#: Binding keys a stamped input may carry. ``map`` (a select's codes),
#: ``kind`` (a typed value such as a date) and ``null`` mean the app or the
#: check would not take arbitrary text, so such an input is never stamped.
_STAMPABLE_BINDING_KEYS = frozenset({"param", "stored"})


def _canary_stamp_param(
    confirmed: Path, public: Sequence[str], row: Mapping[str, Any]
) -> Optional[str]:
    """The one input a canary suffix goes on, or None when none can take it.

    A candidate is a public (never a secret) input that every claim of the
    new record in the confirmed checks binds plainly, whose canary value is
    free text: it has a letter and isn't an email address or a URL. The
    longest value wins (a note rather than a short label), then the name.
    The suffix keeps the record's match unique, so one input is enough.
    """

    import yaml

    try:
        doc = yaml.safe_load(confirmed.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return None
    plain: set[str] = set()
    typed: set[str] = set()
    for effect in doc.get("effects") or []:
        if not isinstance(effect, dict) or not _claims_new_record(
            effect, count_new_only=False
        ):
            continue
        for binding in (effect.get("match") or {}).values():
            if not isinstance(binding, dict) or not isinstance(
                binding.get("param"), str
            ):
                continue
            keys = {k for k, v in binding.items() if v is not None}
            if keys <= _STAMPABLE_BINDING_KEYS:
                plain.add(binding["param"])
            else:
                typed.add(binding["param"])
    candidates = []
    for name in sorted((plain - typed) & set(public)):
        value = row.get(name)
        if (
            isinstance(value, str)
            and any(c.isalpha() for c in value)
            and "@" not in value
            and "://" not in value
        ):
            candidates.append(name)
    if not candidates:
        return None
    return max(candidates, key=lambda name: (len(row[name]), name))


def compile_first_run(
    prompt: str,
    *,
    params: Mapping[str, Any],
    url: Optional[str] = None,
    verify: Union[str, Path],
    expect: Mapping[str, Any],
    on_screen: Sequence[str],
    agent: Any,
    surface: Optional[Mapping[str, Any]] = None,
    surface_config: Optional[Union[str, Path]] = None,
    confirm_checks: PersonOrCallback = None,
    drop_fields: Sequence[str] = (),
    admitter: Any = None,
    person: Optional[str] = None,
    review: Optional[Callable[[str, dict[str, Any]], bool]] = None,
    hold: Optional[Callable[[GateRequest], bool]] = None,
    canary_params: Optional[Sequence[Mapping[str, Any]]] = None,
    unique_canaries: bool = False,
    task_id: Optional[str] = None,
    policy: str = "clinical-write",
    cache_dir: Union[str, Path] = ".openadapt-compile-agent",
    key_dir: Optional[Union[str, Path]] = None,
    model_key: Optional[CustomerModelKey] = None,
    reset: Optional[Callable[[], None]] = None,
    headless: bool = True,
    on_warning: Optional[Callable[[str], None]] = None,
    allow_origins: Sequence[str] = (),
    constants: Sequence[str] = (),
    write_adapter: Optional[Any] = None,
    teach_authorization: Optional[Any] = None,
    before_capture: Optional[Callable[[Any], None]] = None,
) -> CompileResult:
    """Turn an agent's first verified run of ``prompt`` into an admitted program.

    Args:
        prompt: The task, with ``{name}`` for each parameter.
        params: The values for run 1.
        url: The app's entry URL, for a web app.
        surface: For any other app, the deployment ``backend`` section
            (``kind`` plus its target) instead of ``url``. The backend is built
            by :func:`~openadapt_flow.backends.factory.build_backend`, and the
            agent drives it through the surface harness.
        surface_config: Or the deployment file holding that section. Its
            credentials are read from the file on every load and are never
            copied into the task directory.
        verify: A ``verify.yaml`` whose ``verifier:`` section reads the system
            of record (rest, sql, fhir, graphql or file).
        expect: Fields the new record must have, such as ``{"patient_id": "p1"}``.
        on_screen: The record's identity as the screen shows it, such as
            ``["Jane Sample", "MRN P1"]``. Checked before every save.
        agent: :class:`~openadapt_flow.compile_agent.agents.ClaudeAgent`,
            :class:`~openadapt_flow.compile_agent.agents.ScriptedAgent`, or any
            object with ``dialect`` and ``drive(request, harness)``.
        confirm_checks: The person who confirms the proposed checks, or a
            callback that gets them and returns that person's name (None to
            leave them waiting).
        drop_fields: Match fields that person leaves out of the checks.
        admitter: A registered admitter key or policy agent
            (:func:`~openadapt_flow.jit.authority.principal_from_key`).
        person: Without an admitter, the person who reviews, attends the
            canary and admits at a terminal.
        review: With ``person``: shows them the steps, then the canary
            results, and returns True only when they confirm each.
        hold: Asked before every save in run 1; True lets it through.
        canary_params: The values each canary saves, one mapping per canary
            (the last is reused). A canary is a real save on the record the
            task names, so choose values that are safe there. Required.
        unique_canaries: When a record already matches a canary's values
            (an earlier attempt's canary), add a short random suffix to one
            text input of that canary (see :meth:`FirstRunCompiler.admit`).
        model_key: The customer's own model key, for a model-driven agent.
        reset: Called before every run to reset a test app. Tests only.
        before_capture: Trusted Python preparation/preflight on the exact
            owned backend, before recording or actor entry. Reserve a model
            operation only after preflight succeeds. Not a canary/replay hook.
        allow_origins: More origins run 1's browser may reach besides the
            app's (a sign-in host, a CDN). Every other origin is refused.
        constants: More text the agent may type besides the inputs, the
            ``expect`` values and the ``on_screen`` identity.
        write_adapter: The app's
            :class:`~openadapt_flow.teach_scope.WriteAdapter`, so run 1's
            writes are read before they are sent.
        teach_authorization: A person's signed teach authorization
            (:class:`~openadapt_flow.teach_authorization.TeachAuthority`). Run
            1 is scoped by it; without one the draft is refused at admission.

    The agent is called once, only when the task has no draft and no
    admitted program.
    """

    compiler = FirstRunCompiler(
        prompt,
        params=list(params),
        url=url,
        verify=verify,
        expect=expect,
        on_screen=on_screen,
        surface=surface,
        surface_config=surface_config,
        task_id=task_id,
        policy=policy,
        cache_dir=cache_dir,
        key_dir=key_dir,
        reset=reset,
        headless=headless,
        on_warning=on_warning,
        model_key=model_key,
        allow_origins=allow_origins,
        constants=constants,
        write_adapter=write_adapter,
        teach_authorization=teach_authorization,
        before_capture=before_capture,
    )
    jit = compiler._jit()
    first: Optional[CompileResult] = None
    if not jit.admitted:
        if jit.candidate() is None:
            first = compiler.record(agent, params, hold=hold)
            if first.status != "draft":
                return first
        if not (compiler.out_dir / CONFIRMED_FILE).is_file():
            name = _confirmer(confirm_checks, compiler)
            if name is None:
                return first or compiler._result(
                    "draft", "the proposed checks wait for a person"
                )
            compiler.confirm_checks(principal_id=name, drop_fields=drop_fields)
        admitted = compiler.admit(
            admitter=admitter,
            person=person,
            review=review,
            canary_params=canary_params,
            unique_canaries=unique_canaries,
        )
        if first is not None:
            admitted.run1 = first.run1
            admitted.record_check = first.record_check
        if not admitted.admitted:
            return admitted
        result = admitted
    else:
        result = compiler._result(
            "admitted", "already admitted; the agent was not called"
        )
    result.emitted = compiler.emit()
    _write_json(compiler.out_dir / "result.json", result.to_dict())
    return result


def run_compiled(
    task_dir: Union[str, Path],
    /,
    *,
    reset: Optional[Callable[[], None]] = None,
    **params: Any,
) -> ReplayResult:
    """Run a compiled task's admitted program with ``params``.

    No model calls. Every save is read back through the verifier, and the run
    gets a verify-run receipt against the person-confirmed checks. A run that
    doesn't end VERIFIED goes to the exception inbox.
    """

    return run_compiled_params(task_dir, params, reset=reset)


def run_compiled_params(
    task_dir: Union[str, Path],
    params: Mapping[str, Any],
    /,
    *,
    reset: Optional[Callable[[], None]] = None,
) -> ReplayResult:
    """Run input data separately from the fixed task and trusted controls.

    Generated tools use this mapping entry point. Admission, record checks
    and receipts use the same compiler run path as ordinary callers.
    """

    return FirstRunCompiler.load(task_dir, reset=reset).run(**dict(params))


def run_compiled_tool(
    task_dir: Union[str, Path], params: Mapping[str, Any], /
) -> dict[str, Any]:
    """What a generated MCP tool calls: :func:`run_compiled_params`, off the loop.

    An MCP server calls a synchronous tool on its event loop's thread, and the
    browser backend's synchronous Playwright API refuses to start there. The
    run therefore happens on a worker thread with a copy of the caller's
    context (which carries the MCP request binding), while the tool call
    waits for it. Exceptions are raised in the caller unchanged.
    """

    import asyncio
    import contextvars
    import threading

    # The package export, so a caller that instruments it is honored.
    from openadapt_flow import compile_agent as package

    run_params = package.run_compiled_params
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return run_params(task_dir, params).to_dict()
    context = contextvars.copy_context()
    outcome: dict[str, Any] = {}

    def work() -> None:
        try:
            outcome["result"] = context.run(run_params, task_dir, params).to_dict()
        except BaseException as exc:  # handed back to the tool call
            outcome["error"] = exc

    worker = threading.Thread(target=work, name="openadapt-compiled-tool")
    worker.start()
    worker.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]
