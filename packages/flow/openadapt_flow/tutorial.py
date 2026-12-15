"""The bundled tutorial: the free path, end to end, that actually VERIFIES.

Why this module exists
----------------------

``replay`` runs the ``demo`` execution profile, whose contract sets
``require_effect_contracts=False``.  ``classify_execution_outcome`` therefore
maps every completed demo run to ``COMPLETED_UNVERIFIED`` unconditionally --
correctly, because a demo run proves nothing about a system of record.  Under
that profile ``VERIFIED`` is unreachable by construction, and it MUST stay
unreachable: a profile that can print ``VERIFIED`` without effect evidence is
exactly the failure this product exists to prevent.

The honest fix is not to loosen the profile.  It is to give the tutorial the
evidence the ``standard`` profile already demands, and then run it under that
profile.  Concretely, three things change and nothing is relaxed:

1. **A real system of record.**  The bundled MockMed application is served
   through its transactional persistence boundary
   (:mod:`openadapt_flow.mockmed.fault_server`) with ``?fault=ok``, so a save
   reaches a backend store instead of only mutating an in-page object.  That
   store is readable out of band at ``GET /api/db`` -- a path the application
   itself never calls, so the screen cannot influence what the verifier reads.
2. **A real effect contract.**  The demonstration is recorded with a
   ``system_of_record_reader`` attached, so each event retains the OBSERVED
   before/after record delta.  The compiler then DERIVES the effect contract
   from that delta (:mod:`openadapt_flow.compiler.effect_mining`); it is not
   hand-written, and a placeholder effect is refused here rather than trusted.
3. **A real admission.**  The run is admitted through the unmodified
   fail-closed :func:`~openadapt_flow.run_gate.evaluate_run_gate` under the
   ``standard`` profile against the shipped ``clinical-write`` policy, and
   executed with a :class:`RestRecordVerifier` reading ``/api/db``.

The outcome is ``VERIFIED`` because the write was independently confirmed in a
system of record at ``INDEPENDENT_SYSTEM`` tier, above the tier the profile
requires.  If any contract is unmet the gate refuses and this module fails
loudly rather than degrading the claim.

One further deliberate difference from
:func:`openadapt_flow.demo_driver.record_triage_demo`: the tutorial does not
demonstrate the login screen.  Typing a credential into a recording produces an
artifact whose plaintext value is a secret carrier for no evidentiary gain, and
the demonstration proves exactly as much without it.  That removes a hazard
rather than redacting one.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from openadapt_flow.loopback import is_loopback

#: The guided tutorial pauses before each scripted demonstration action and
#: each replay step. The fast tutorial keeps a zero delay.
GUIDED_PRESENTATION_DELAY_S = 1.0

#: A tutorial delay is a presentation aid, not an unbounded runtime wait.
MAX_PRESENTATION_DELAY_S = 5.0

#: How long the scripted demonstration waits for its save to reach the system
#: of record before the recorder's after-snapshot, as a person waits for the
#: saved banner. A save that has not landed by then shows no delta, and the
#: compiler emits the placeholder the tutorial refuses.
SAVE_LANDS_TIMEOUT_S = 10.0

#: The note typed during the tutorial.  Synthetic, constant, and free of
#: anything that could be mistaken for a real clinical note.
TUTORIAL_NOTE = "Synthetic follow-up in two weeks"

#: Default workflow name, matching the name the launcher's quickstart uses.
TUTORIAL_WORKFLOW_NAME = "local-quickstart"

#: The policy the tutorial is certified against.  The shipped healthcare-write
#: policy, not a permissive one: the tutorial has nothing to hide from it.
TUTORIAL_POLICY = "clinical-write"

#: The tutorial's entry query.  ``fault=ok`` routes the save through the real
#: backend (the control mode: the write is persisted normally), and
#: ``idempotency=demo`` makes the application send a stable logical-operation
#: key so the mined contract can assert at-most-once honestly.
TUTORIAL_ENTRY_QUERY = "?fault=ok&idempotency=demo#tasks"

#: The fault mode ``--break-it`` injects.  ``partial`` is a partial save: the
#: backend stores the encounter but drops the typed note, as real apps do when
#: a field fails a length, encoding or mapping rule without an error.  The app
#: shows its usual saved message and the note it just sent.  Reopening the
#: record shows the encounter with a blank note -- what a careful person sees
#: when they check their work, and what the record check reads.
TUTORIAL_BREAK_FAULT = "partial"

#: The entry query for the ``--break-it`` rerun.  Identical to the clean
#: query except for the fault mode; the bundle, the policy, the gate, and the
#: verifier are all unchanged.
TUTORIAL_BREAK_ENTRY_QUERY = f"?fault={TUTORIAL_BREAK_FAULT}&idempotency=demo#tasks"


class TutorialError(RuntimeError):
    """A tutorial stage did not produce the evidence it claims."""


@dataclass
class BreakItResult:
    """What the ``--break-it`` rerun proved, for the CLI's narrative.

    Every field is read from the halted run's own report or from the fault
    server's ground-truth store -- nothing here is scripted output.
    """

    run_dir: Path
    report_path: Path
    fault: str
    execution_outcome: str
    transaction_outcome: Optional[str]
    transaction_billable: Optional[bool]
    #: The consequential step's on-screen postconditions all passed: the app
    #: showed its saved message, so the screen alone looked like a good save.
    screen_claimed_success: bool
    #: The saved message's text as observed on screen at the halt, if any.
    screen_claim_text: Optional[str]
    effects_required: int
    effects_refuted: int
    #: The engine's own explanation of the halt, verbatim from the report.
    halt_reason: str
    #: Rows in the independent system of record after the run.  On the
    #: partial save the encounter row exists, so this is 1.
    system_of_record_records: int
    #: Of those rows, how many hold the note exactly as it was typed (0: the
    #: save kept the encounter and dropped the note).
    notes_as_typed: int


@dataclass
class TutorialResult:
    """What the tutorial produced, for the CLI and the regression test."""

    recording_dir: Path
    bundle_dir: Path
    run_dir: Path
    execution_outcome: str
    transaction_outcome: Optional[str]
    execution_profile: Optional[str]
    transaction_billable: Optional[bool]
    model_calls: int
    effects_required: int
    effects_confirmed: int
    effect_tier: Optional[int]
    bundle_digest: Optional[str]
    system_of_record_records: int
    # The report can classify a VERIFIED production-profile transaction as
    # billable. This local-only tutorial never reports usage to Cloud.
    reported_to_metering: bool = False
    receipt_paths: dict[str, Path] = field(default_factory=dict)
    #: Present only when the tutorial ran with ``break_it=True``: the same
    #: certified bundle, rerun against a backend that drops the typed note,
    #: and the engine's halt that caught it.
    break_it: Optional[BreakItResult] = None


def _next_steps_block() -> str:
    """The closing block the CLI prints after a plain VERIFIED tutorial run.

    Only the success rail earns it: a halt or a ``--break-it`` rerun ends on
    its own narrative instead.  The links match the flagship OpenAdapt
    README so every surface points at the same three destinations.
    """

    return (
        "That run made no model call and sent nothing off this computer.\n"
        "  What it proves        https://openadapt.ai/execute\n"
        "  Run it on your work   https://openadapt.ai/qualify\n"
        "  Community             https://discord.gg/yF527cQbDG"
    )


def outcome_epilogue_lines(
    *,
    what: str,
    why_safe: str,
    next_command: str,
) -> list[str]:
    """The three-line outcome epilogue: what / why-safe / exact next command.

    Presentation only -- every caller keeps its own exit code and fail-closed
    semantics unchanged. Shared by the replay finisher, the lint failure path,
    and the tutorial so every non-VERIFIED ending speaks with one voice.
    """

    return [
        f"What happened: {what}.",
        f"Why this is safe: {why_safe}.",
        f"Next command: {next_command}",
    ]


def tutorial_epilogue(result: "TutorialResult") -> list[str]:
    """The epilogue for a NON-VERIFIED tutorial run (never printed on success).

    A halt or unverified completion is a correct result but earns no receipt;
    these lines say what happened, why that is the safe behavior, and give the
    exact next command instead of leaving the operator at a dead end.
    """

    from openadapt_flow.cli_hints import command

    outcome = result.execution_outcome
    if outcome == "COMPLETED_UNVERIFIED":
        what = (
            f"the run completed on screen but ended {outcome} -- no independent "
            "system-of-record proof, so no receipt was issued"
        )
        why_safe = (
            "a demo-profile completion can never claim success under Flow; "
            "only independently confirmed writes earn VERIFIED"
        )
        next_command = (
            command(f"scaffold-verifier {result.recording_dir}")
            + "   # draft an oracle, wire deployment.yaml effects:, re-run under "
            "the standard profile"
        )
    else:  # HALTED / FAILED / ROLLED_BACK
        what = (
            f"the run stopped at a governed check and ended {outcome} -- no "
            "receipt was issued for an unproven run"
        )
        why_safe = (
            "the engine reports only what independent evidence proves; halting "
            "on a failed check is the fail-closed contract working"
        )
        next_command = command(f"explain {result.run_dir}")
    return outcome_epilogue_lines(
        what=what, why_safe=why_safe, next_command=next_command
    )


def _http_json(url: str, *, method: str = "GET", body: Any = None) -> Any:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = Request(  # noqa: S310 - loopback only, built from serve()'s URL
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    # A loopback request never goes through HTTP_PROXY or HTTPS_PROXY: a
    # company proxy can't reach this computer's own demo app and answers 400.
    opener = build_opener(ProxyHandler({})).open if is_loopback(url) else urlopen
    with opener(request, timeout=10) as response:  # noqa: S310
        payload = response.read().decode("utf-8")
    return json.loads(payload) if payload else None


def _records(base_url: str) -> list[dict[str, Any]]:
    """Read the independent system of record, out of band from the screen."""

    snapshot = _http_json(f"{base_url.rstrip('/')}/api/db")
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("records"), list):
        raise TutorialError("system of record returned an unexpected shape")
    return [record for record in snapshot["records"] if isinstance(record, dict)]


def _center(page: Any, selector: str) -> tuple[int, int]:
    locator = page.locator(selector).first
    locator.wait_for(state="visible")
    box = locator.bounding_box()
    if box is None:  # pragma: no cover - visible implies a box
        raise TutorialError(f"no bounding box for {selector!r}")
    return int(box["x"] + box["width"] / 2), int(box["y"] + box["height"] / 2)


def _validated_presentation_delay(value: float) -> float:
    delay = float(value)
    if not 0.0 <= delay <= MAX_PRESENTATION_DELAY_S:
        raise TutorialError(
            "presentation delay must be between 0 and "
            f"{MAX_PRESENTATION_DELAY_S:g} seconds"
        )
    return delay


def _presentation_pause(
    delay_s: float, *, sleep: Callable[[float], None] = time.sleep
) -> None:
    """Pause one tutorial stage without changing production runtime timing."""

    delay = _validated_presentation_delay(delay_s)
    if delay:
        sleep(delay)


def _presentation_replayer_type(replayer_type: type[Any], delay_s: float) -> type[Any]:
    """Return a tutorial-only replayer type that pauses once per IR step."""

    delay = _validated_presentation_delay(delay_s)
    if not delay:
        return replayer_type

    class PresentationReplayer(replayer_type):
        def _run_step(self, *args: Any, **kwargs: Any) -> Any:
            _presentation_pause(delay)
            return super()._run_step(*args, **kwargs)

    return PresentationReplayer


def record_tutorial(
    base_url: str,
    recording_dir: Path,
    *,
    headed: bool = False,
    presentation_delay_s: float = 0.0,
    encryption_key: Optional[str] = None,
) -> Path:
    """Record the triage demonstration WITH system-of-record observation.

    ``encryption_key`` records an encrypted (sealed) recording; see
    :mod:`openadapt_flow.sealed_set`.

    Every action goes through the ordinary :class:`~openadapt_flow.recorder.Recorder`,
    so frames and events are captured exactly as a human demonstration would be.
    The one addition is ``system_of_record_reader``: after each action the
    recorder snapshots ``GET /api/db``, and the compiler mines the effect
    contract from the delta those snapshots show.
    """

    from openadapt_flow.backends.playwright_backend import PlaywrightBackend
    from openadapt_flow.recorder import Recorder

    delay = _validated_presentation_delay(presentation_delay_s)
    if encryption_key is None:
        from openadapt_flow import at_rest
        from openadapt_flow import sealed_set as _sealed

        # Encrypted by default, like `record` (docs/phi_at_rest.md).
        if at_rest.seal_new("a recording", recording_dir):
            encryption_key = _sealed.recording_key()
    _http_json(f"{base_url.rstrip('/')}/api/reset", method="POST", body={})
    entry_url = f"{base_url.rstrip('/')}/{TUTORIAL_ENTRY_QUERY}"
    backend, close = PlaywrightBackend.launch(entry_url, headless=not headed)
    try:
        page = backend.page
        # The recorder reads the system of record before each action and again
        # once the screen settles. The screen can settle while the save request
        # is still in flight, so for the save the after-read waits (bounded)
        # for the write to land instead of racing it.
        save_watch: dict[str, int] = {}

        def read_records() -> list[dict[str, Any]]:
            records = _records(base_url)
            calls = save_watch.get("calls")
            if calls is None:
                return records
            save_watch["calls"] = calls + 1
            if calls == 0:  # the read before the save click
                save_watch["baseline"] = len(records)
                return records
            deadline = time.monotonic() + SAVE_LANDS_TIMEOUT_S
            while (
                len(records) <= save_watch["baseline"] and time.monotonic() < deadline
            ):
                time.sleep(0.05)
                records = _records(base_url)
            save_watch.clear()
            return records

        recorder = Recorder(
            backend,
            recording_dir,
            app_url=entry_url,
            system_of_record_reader=read_records,
            encryption_key=encryption_key,
        )

        def save() -> None:
            save_watch["calls"] = 0
            recorder.click(*_center(page, "#save-encounter"))

        def demonstrate(action: Callable[[], None]) -> None:
            _presentation_pause(delay)
            action()

        demonstrate(lambda: recorder.click(*_center(page, ".open-btn")))
        demonstrate(lambda: recorder.click(*_center(page, "#new-encounter")))
        demonstrate(lambda: recorder.click(*_center(page, "#type-triage")))
        demonstrate(lambda: recorder.click(*_center(page, "#note")))
        demonstrate(lambda: recorder.type_text(TUTORIAL_NOTE, param="note"))
        demonstrate(save)
        page.wait_for_selector("#saved-banner", state="visible")
        page.wait_for_timeout(250)
        return recorder.finish()
    finally:
        close()


def record_tutorial_interactive(base_url: str, recording_dir: Path) -> Path:
    """Record the bundled workflow from a real human browser demonstration."""

    from openadapt_flow.interactive_recorder import record_interactive

    _http_json(f"{base_url.rstrip('/')}/api/reset", method="POST", body={})
    baseline_records = len(_records(base_url))
    entry_url = f"{base_url.rstrip('/')}/{TUTORIAL_ENTRY_QUERY}"
    print(
        "\nGuided recording\n"
        "  1. Open the first task.\n"
        "  2. Select New encounter, then Triage.\n"
        "  3. Select the Note field and type a short synthetic note.\n"
        "  4. Select Save encounter.\n"
        "  5. Wait for the saved message. The recording browser closes "
        "automatically.\n"
        "\nOpenAdapt records your actions and observes the separate local "
        "system of record."
    )
    return record_interactive(
        entry_url,
        recording_dir,
        param_fields=("note",),
        headless=False,
        system_of_record_reader=lambda: _records(base_url),
        stop_when=lambda: len(_records(base_url)) > baseline_records,
    )


def consequential_step(workflow: Any) -> Any:
    """The single consequential, effect-bound step the compiler derived.

    Fails loudly on a placeholder effect.  The compiler emits one when the
    demonstration showed a consequential write whose system-of-record binding
    was not derivable; trusting it would mean verifying an invented endpoint.
    """

    candidates = [
        step for step in workflow.steps if step.risk == "irreversible" and step.effects
    ]
    if len(candidates) != 1:
        raise TutorialError(
            "expected exactly one consequential effect-bound step; observed "
            f"{[step.id for step in candidates]}"
        )
    step = candidates[0]
    if any(effect.needs_operator_confirmation for effect in step.effects):
        raise TutorialError(
            "the compiler emitted an UNBOUND placeholder effect: the "
            "demonstration observed no system-of-record delta to bind, so "
            "there is nothing to verify against and the tutorial refuses to "
            "claim otherwise"
        )
    if not any(effect.kind.value == "record_written" for effect in step.effects):
        raise TutorialError(
            "mined effects do not assert a written record: "
            f"{sorted(effect.kind.value for effect in step.effects)}"
        )
    return step


def certify_tutorial(workflow: Any) -> Any:
    """Certify the compiled bundle against the shipped ``clinical-write`` policy.

    The same evaluation ``openadapt-flow certify <bundle> --policy clinical-write``
    performs.  Nothing here suppresses a violation.
    """

    from openadapt_flow.policy import evaluate_policy, load_policy

    report = evaluate_policy(
        workflow,
        load_policy(TUTORIAL_POLICY),
        require_current_risk_certification=True,
    )
    if not report.passed:
        raise TutorialError(
            f"the tutorial bundle is NOT certified under {TUTORIAL_POLICY!r}:\n"
            f"{report.render()}"
        )
    return report


def run_tutorial_workflow(
    *,
    base_url: str,
    workflow: Any,
    bundle_dir: Path,
    run_dir: Path,
    headed: bool = False,
    entry_query: Optional[str] = None,
    presentation_delay_s: float = 0.0,
    params: Optional[dict[str, str]] = None,
) -> Any:
    """Admit and execute the tutorial under the ``standard`` profile.

    ``entry_query`` defaults to the clean :data:`TUTORIAL_ENTRY_QUERY`; the
    ``--break-it`` rerun passes :data:`TUTORIAL_BREAK_ENTRY_QUERY` instead.
    Nothing else differs between the two runs: same bundle, same policy, same
    gate, same verifier.

    ``params`` supplies this run's inputs (the note); by default the run
    replays the demonstrated values. The run authorization binds them, and
    the bundle on disk is unchanged.
    """

    from openadapt_flow.backends.playwright_backend import PlaywrightBackend
    from openadapt_flow.deployment import (
        DeploymentConfig,
        PolicySection,
    )
    from openadapt_flow.execution_profiles import (
        ExecutionProfile,
        execution_profile_contract,
    )
    from openadapt_flow.run_gate import build_runtime_authorization, evaluate_run_gate
    from openadapt_flow.runtime import Replayer

    if entry_query is None:
        entry_query = TUTORIAL_ENTRY_QUERY
    delay = _validated_presentation_delay(presentation_delay_s)
    _http_json(f"{base_url.rstrip('/')}/api/reset", method="POST", body={})
    entry_url = f"{base_url.rstrip('/')}/{entry_query}"

    # The independent oracle: it reads the backend store over HTTP, never the
    # screen, so a saved message cannot make it confirm anything.
    verifier = _build_demo_effect_verifier(base_url)
    gate = evaluate_run_gate(
        workflow,
        bundle_dir=bundle_dir,
        deployment=DeploymentConfig(policy=PolicySection(policy=TUTORIAL_POLICY)),
        effect_verifier=verifier,
        profile_contract=execution_profile_contract(ExecutionProfile.STANDARD),
        effective_durable=True,
        effective_require_settled=True,
    )
    if not gate.passed:
        raise TutorialError(
            "the standard run gate REFUSED the tutorial bundle; nothing was "
            f"executed:\n{gate.render()}"
        )
    replay_params = {
        "note": str(getattr(workflow, "params", {}).get("note", TUTORIAL_NOTE)),
        **(params or {}),
    }
    authorization = build_runtime_authorization(
        workflow,
        gate,
        approval_source="openadapt-flow-tutorial",
        params=replay_params,
    )

    backend, close = PlaywrightBackend.launch(entry_url, headless=not headed)
    try:
        replayer_type = _presentation_replayer_type(Replayer, delay)
        replayer = replayer_type(
            backend,
            effect_verifier=verifier,
            governed_authorization=authorization,
            durable=True,
            require_settled=True,
        )
        # MockMed is synthetic: the report says so (``synthetic_app``) from its
        # first write, so only the demo key ever signs it, receipts on or off.
        replayer.synthetic_app = True
        return replayer.run(
            workflow.model_copy(deep=True),
            params=replay_params,
            bundle_dir=bundle_dir,
            run_dir=run_dir,
            execution_target_kind="web",
            execution_origin=base_url.rstrip("/"),
            execution_entry_url=entry_url,
        )
    finally:
        close()


def run_tutorial(
    work_dir: Path | str,
    *,
    headed: bool = False,
    name: str = TUTORIAL_WORKFLOW_NAME,
    emit_receipt: bool = True,
    interactive_record: bool = False,
    presentation_delay_s: float = 0.0,
    echo: Optional[Callable[[str], None]] = None,
    break_it: bool = False,
) -> TutorialResult:
    """Run the complete free path and return its evidence.

    Stages: serve -> record -> compile -> certify -> run (standard profile,
    independent effect verification) -> receipt.

    With ``break_it=True`` the SAME certified bundle is then rerun against a
    backend that injects the :data:`TUTORIAL_BREAK_FAULT` fault -- the save
    keeps the encounter but drops the typed note, while the app still shows
    it as saved -- and the engine is expected to HALT when the record it
    reads back has a blank note.  The rerun's evidence lands in ``<work_dir>/run-broken`` and on
    :attr:`TutorialResult.break_it`.  If the engine does NOT halt, this
    function raises: an uncaught injected fault is a product failure, never a
    tutorial variant.

    Raises:
        TutorialError: a stage produced insufficient evidence.  Nothing here
            downgrades a requirement to make a stage pass.
    """

    say = echo or (lambda message: None)
    delay = _validated_presentation_delay(presentation_delay_s)
    root = Path(work_dir)
    root.mkdir(parents=True, exist_ok=True)
    recording_dir = root / "recording"
    bundle_dir = root / "bundle"
    run_dir = root / "run"

    import contextlib

    from openadapt_flow import _prewarm as prewarm
    from openadapt_flow.backends._browser_process import shared_browser

    # Load OpenCV and the OCR models while the browser starts; recording,
    # compiling, and replay all need them.
    prewarm.start()
    visible = headed or interactive_record or delay > 0
    with contextlib.ExitStack() as browsers:
        if not interactive_record:
            # One browser process for every run; each run gets a fresh context.
            browsers.enter_context(shared_browser(headless=not visible))
            if break_it and visible != headed:
                browsers.enter_context(shared_browser(headless=not headed))
        return _run_tutorial_stages(
            root,
            recording_dir=recording_dir,
            bundle_dir=bundle_dir,
            run_dir=run_dir,
            headed=headed,
            visible=visible,
            name=name,
            emit_receipt=emit_receipt,
            interactive_record=interactive_record,
            delay=delay,
            say=say,
            break_it=break_it,
        )


def _run_tutorial_stages(
    root: Path,
    *,
    recording_dir: Path,
    bundle_dir: Path,
    run_dir: Path,
    headed: bool,
    visible: bool,
    name: str,
    emit_receipt: bool,
    interactive_record: bool,
    delay: float,
    say: Callable[[str], None],
    break_it: bool,
) -> TutorialResult:
    """The stages of :func:`run_tutorial`, inside its shared browser."""
    from openadapt_flow.compiler import compile_recording
    from openadapt_flow.mockmed.fault_server import serve
    from openadapt_flow.report import render_run_report

    base_url, _db, stop = serve()
    try:
        say("[1/5] Record the demonstration against a real persistence boundary")
        if interactive_record:
            record_tutorial_interactive(base_url, recording_dir)
        else:
            record_tutorial(
                base_url,
                recording_dir,
                headed=visible,
                presentation_delay_s=delay,
            )

        say("[2/5] Compile and propose a fixture-specific effect contract")
        workflow = compile_recording(
            recording_dir, bundle_dir, name=name, mine_effects=True
        )
        save = consequential_step(workflow)
        say(
            f"      {len(save.effects)} system-of-record effect proposal(s) "
            f"derived from the fixture's record delta on {save.id}; review "
            "is required for a real deployment"
        )

        say(f"[3/5] Certify against the {TUTORIAL_POLICY} policy")
        certify_tutorial(workflow)

        say("[4/5] Admit and execute under the standard profile")
        started = time.monotonic()
        report = run_tutorial_workflow(
            base_url=base_url,
            workflow=workflow,
            bundle_dir=bundle_dir,
            run_dir=run_dir,
            headed=visible,
            presentation_delay_s=delay,
        )
        render_run_report(run_dir)
        elapsed = time.monotonic() - started
        record_count = len(_records(base_url))
        say(
            f"      {report.execution_outcome} in {elapsed:.1f}s; "
            f"{report.model_calls} model calls; the system of record holds "
            f"{record_count} record(s)"
        )
    finally:
        stop()

    envelope = report.outcome_envelope
    tier: Optional[int] = None
    for step_result in report.results:
        for evidence in step_result.effect_evidence:
            if (
                evidence.final_verdict == "confirmed"
                and evidence.verification_tier is not None
            ):
                value = int(evidence.verification_tier)
                tier = value if tier is None else min(tier, value)

    result = TutorialResult(
        recording_dir=recording_dir,
        bundle_dir=bundle_dir,
        run_dir=run_dir,
        execution_outcome=str(report.execution_outcome),
        transaction_outcome=report.transaction_outcome,
        execution_profile=report.execution_profile,
        transaction_billable=report.transaction_billable,
        model_calls=int(report.model_calls),
        effects_required=(
            int(envelope.required_contracts.effect) if envelope is not None else 0
        ),
        effects_confirmed=(
            int(envelope.passed_contracts.effect) if envelope is not None else 0
        ),
        effect_tier=tier,
        bundle_digest=report.bundle_content_digest,
        system_of_record_records=record_count,
    )

    from openadapt_flow.receipt_record import receipt_after_run

    # The signed receipt, for any outcome; the run summary below is separate.
    # The report says MockMed is synthetic, so the demo key signs it; only the
    # report this tutorial ran, never one put in its place meanwhile.
    receipt_after_run(run_dir, expected_report=report)

    if emit_receipt:
        # One rail, one rule: the shareable artifact is the SUCCESS rail, and
        # only a VERIFIED run may use it -- exactly what ``report-run``
        # enforces. A halt is a correct, useful result, but it is not a
        # success and must not be dressed as one.
        if report.execution_outcome != "VERIFIED":
            say(
                "[5/5] No run summary: the shareable artifact is the success rail, "
                f"and this run is {report.execution_outcome}. The run's own "
                "evidence is in REPORT.md."
            )
        else:
            from openadapt_flow.receipt import _build_tutorial_receipt, write_receipt

            say("[5/5] Write the run summary")
            receipt = _build_tutorial_receipt(report)
            result.receipt_paths = write_receipt(receipt, run_dir)

    if break_it:
        result.break_it = _run_break_it(
            workflow=workflow,
            bundle_dir=bundle_dir,
            run_dir=root / "run-broken",
            headed=headed,
            say=say,
        )
    return result


def _run_break_it(
    *,
    workflow: Any,
    bundle_dir: Path,
    run_dir: Path,
    headed: bool,
    say: Callable[[str], None],
) -> BreakItResult:
    """Rerun the certified bundle against a partial save and prove the halt.

    The backend now runs in ``partial`` fault mode: it stores the encounter
    but drops the typed note.  The app still closes the form and shows its
    saved message, so every on-screen check passes.  Reading the record back
    shows the note is blank, and the run must end HALTED because of it.
    """

    from openadapt_flow.mockmed.fault_server import serve
    from openadapt_flow.report import render_run_report

    say("")
    say("[break-it] Rerun the SAME certified bundle, but this time the app")
    say(f"[break-it] runs fault mode {TUTORIAL_BREAK_FAULT!r}: it saves the encounter")
    say("[break-it] and drops the typed note.")
    base_url, _db, stop = serve()
    try:
        report = run_tutorial_workflow(
            base_url=base_url,
            workflow=workflow,
            bundle_dir=bundle_dir,
            run_dir=run_dir,
            headed=headed,
            entry_query=TUTORIAL_BREAK_ENTRY_QUERY,
        )
        records = _records(base_url)
    finally:
        stop()
    report_path = render_run_report(run_dir)

    if report.execution_outcome != "HALTED":
        raise TutorialError(
            "the engine FAILED to catch the injected fault: the broken run "
            f"ended {report.execution_outcome} instead of HALTED. This is a "
            "product failure, not a tutorial variant; do not trust this build "
            "with a consequential write."
        )

    save_step = consequential_step(workflow)
    step_result = next(
        (result for result in report.results if result.step_id == save_step.id), None
    )
    refuted = sum(
        1
        for result in report.results
        for evidence in result.effect_evidence
        if evidence.final_verdict == "refuted"
    )
    claim_text: Optional[str] = None
    if report.halt is not None:
        claim_text = next(
            (text for text in report.halt.observed_texts if "saved" in text.lower()),
            None,
        )
    typed_note = TUTORIAL_NOTE
    params = getattr(workflow, "params", None)
    if isinstance(params, dict):
        typed_note = str(params.get("note", TUTORIAL_NOTE))
    notes_as_typed = sum(1 for record in records if record.get("note") == typed_note)
    envelope = report.outcome_envelope
    say(
        f"[break-it] {report.execution_outcome}: the record holds "
        f"{len(records)} encounter(s), {notes_as_typed} with the note as typed."
    )
    return BreakItResult(
        run_dir=run_dir,
        report_path=report_path,
        fault=TUTORIAL_BREAK_FAULT,
        execution_outcome=str(report.execution_outcome),
        transaction_outcome=report.transaction_outcome,
        transaction_billable=report.transaction_billable,
        screen_claimed_success=bool(step_result and step_result.postconditions_ok),
        screen_claim_text=claim_text,
        effects_required=(
            int(envelope.required_contracts.effect) if envelope is not None else 0
        ),
        effects_refuted=refuted,
        halt_reason=(report.halt.reason if report.halt is not None else ""),
        system_of_record_records=len(records),
        notes_as_typed=notes_as_typed,
    )


def run_demo_workflow_replay(
    *,
    workflow: Any,
    bundle_dir: Path,
    run_dir: Path,
    break_it: bool = False,
) -> Any:
    """Serve the bundled MockMed demo app and replay a workflow bundle against it."""

    from openadapt_flow.mockmed.fault_server import serve as serve_mockmed

    stop: Optional[Callable[[], None]] = None
    try:
        base_url, _db, stop = serve_mockmed(port=0)
        entry_query = TUTORIAL_BREAK_ENTRY_QUERY if break_it else TUTORIAL_ENTRY_QUERY
        return run_tutorial_workflow(
            base_url=base_url,
            workflow=workflow,
            bundle_dir=bundle_dir,
            run_dir=run_dir,
            headed=False,
            entry_query=entry_query,
        )
    finally:
        if stop is not None:
            stop()


def serve_demo_app(*, port: int = 0) -> tuple[str, Callable[[], None]]:
    """Serve the bundled MockMed demo app on a local port."""

    from openadapt_flow.mockmed.server import serve

    return serve(port=port)


def demo_app_is_tasks_bundle(workflow: Any) -> bool:
    """Whether a bundle recorded on MockMed starts on ``#tasks`` (e.g. tutorial)."""
    if getattr(workflow, "name", None) == "local-quickstart":
        return True
    steps = getattr(workflow, "steps", None) or []
    if any(getattr(step, "effects", None) for step in steps):
        return True
    if steps:
        first = steps[0]
        intent = str(getattr(first, "intent", "") or "").lower()
        target = getattr(first, "target", None)
        selector = str(getattr(target, "dom_selector", "") or "")
        text = str(getattr(target, "text", "") or "").lower()
        if ".open-btn" in selector or text == "open" or "click 'open'" in intent:
            return True
    return False


def demo_app_entry_url(base_url: str, *, workflow: Any, drift: Optional[str]) -> str:
    """Build the entry URL for ``flow replay --demo-app``."""
    if not demo_app_is_tasks_bundle(workflow):
        if not drift:
            return base_url
        return f"{base_url.rstrip('/')}/?drift={drift}"
    query_parts = ["fault=ok", "idempotency=demo"]
    if drift:
        query_parts.append(f"drift={drift}")
    return f"{base_url.rstrip('/')}/?{'&'.join(query_parts)}#tasks"


def _build_demo_effect_verifier(base_url: str) -> Any:
    """Build the independent MockMed system-of-record verifier for ``base_url``."""
    from openadapt_flow.deployment import EffectsConfig, build_effect_verifier
    from openadapt_flow.mockmed.fault_server import MOCKMED_RECORDS_READ_CONTRACT

    verifier = build_effect_verifier(
        EffectsConfig.model_validate(
            {
                **MOCKMED_RECORDS_READ_CONTRACT,
                "base_url": base_url,
                "timeout_s": 2.0,
                "poll_interval_s": 0.05,
            }
        )
    )
    if verifier is None:
        raise ValueError("the fixture record contract built no verifier")
    return verifier


def start_demo_app_for_replay(
    *,
    workflow: Any,
    drift: Optional[str] = None,
) -> tuple[str, Callable[[], None], Any]:
    """Start MockMed for ``flow replay --demo-app`` and return ``(url, stop, verifier)``.

    For tasks bundles (such as the tutorial bundle), serves the fault-injectable
    MockMed backend on ``#tasks`` and wires its independent system-of-record
    ``EffectVerifier`` (``MOCKMED_RECORDS_READ_CONTRACT``) so declared
    consequential effects are verified against ``/api/db``. The Demo profile
    still classifies completed replays as ``COMPLETED_UNVERIFIED`` rather than
    ``VERIFIED``.
    """
    effect_verifier: Any = None
    if demo_app_is_tasks_bundle(workflow):
        from openadapt_flow.mockmed.fault_server import serve as serve_fault_demo

        base_url, _db, stop = serve_fault_demo(port=0)
        effect_verifier = _build_demo_effect_verifier(base_url)
    else:
        base_url, stop = serve_demo_app(port=0)
    url = demo_app_entry_url(base_url, workflow=workflow, drift=drift)
    return url, stop, effect_verifier


def demo_execute_admissions() -> tuple[Any, ...]:
    """Return the bundled demo Execute admissions for ``--seed-mockmed``."""

    from openadapt_flow.mockmed.execute_seed import demo_admissions

    return demo_admissions()


def seed_demo_reward(
    data_dir: Path, key: Any, issuer_key_id: str
) -> tuple[dict[str, Path], Path, Path]:
    """Seed the bundled demo reward bundles and return (bundles, db, screen)."""

    from openadapt_flow.mockmed.reward_seed import seed_mockmed

    paths = seed_mockmed(data_dir, key, issuer_key_id)
    store = Path(data_dir) / "mockmed"
    return paths, store / "records.db", store / "screen.json"


def seed_demo_reward_signed(
    data_dir: Path, contract: Optional[str]
) -> tuple[dict[str, Path], tuple[Path, Path], str]:
    """Seed the demo reward bundles, signed with the demo key.

    The seeded contracts are about the bundled synthetic app, so the demo key
    signs them, never the worker's own key, and each carries the synthetic-app
    marker so a worker that loads it later signs with the demo key too.
    Returns (bundles, (db, screen), contract); ``contract`` defaults to the
    tier-2 bundle.
    """

    from openadapt_flow.execute.keys import (
        DEMO_KEY_DIR,
        fingerprint_of,
        key_dir,
        load_or_create_private_key,
    )

    demo_signer = load_or_create_private_key(
        Path(data_dir) / DEMO_KEY_DIR,
        demo=True,
        extra_key_dirs=(key_dir(Path(data_dir)),),
    )
    issuer = "self_signed:" + fingerprint_of(demo_signer.public_key())
    paths, store_db, store_screen = seed_demo_reward(data_dir, demo_signer, issuer)
    return paths, (store_db, store_screen), contract or str(paths["tier2"])
