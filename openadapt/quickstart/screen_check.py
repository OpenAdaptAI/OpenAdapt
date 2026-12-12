"""Check each save the way a careful person does: the screen, then the record.

The quickstart's program is compiled from a copy of the demonstration that
keeps no system-of-record snapshots, the way a customer without database
access records it. So the compiler mines the check a person makes after
saving: the save's screen (the form closed, no error, the typed value shown
under its label), and then the record reopened. A run is checked only when
the reopened record shows every typed value.

Every run goes through the engine's run gate (it refuses a program it can't
check) under the shipped ``screen-write`` policy and the Standard profile, with
:class:`~openadapt_flow.runtime.effects.onscreen.OnScreenReadbackVerifier`
as its only verifier. Nothing here reads the app's database.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

#: The shipped policy the quickstart's program is certified and gated under.
SCREEN_POLICY = "screen-write"
#: The demo app with its server-side save path. ``partial`` keeps the record
#: but drops its note while the app still says the encounter was saved.
CLEAN_ENTRY = "?fault=ok#tasks"
LOOKS_FINE_ENTRY = "?fault=partial#tasks"

_SOR_KEYS = ("sor_before", "sor_after", "sor_t_before", "sor_t_after")


class ScreenCheckError(RuntimeError):
    """The program can't be checked on screen; the quickstart stops."""


def flow_marks_synthetic_runs() -> bool:
    """Whether the installed Flow writes ``synthetic_app`` into a run's report
    and signs that run only with its demo key.

    A Flow without it (4.2.0 and earlier) saves an unmarked report, and a
    later sweep would sign that run on the synthetic app with this computer's
    Seal key.
    """
    import inspect

    try:
        from openadapt_flow.ir import RunReport
        from openadapt_flow.offline_seal import demo_signer_for  # noqa: F401
        from openadapt_flow.receipt_record import receipt_after_run
    except ImportError:
        return False
    try:
        accepts = "synthetic" in inspect.signature(receipt_after_run).parameters
    except (TypeError, ValueError):
        return False
    return accepts and "synthetic_app" in RunReport.model_fields


@dataclass
class ScreenCheck:
    """What one save's check read, from the run's own report."""

    #: How the save was checked: "reopened", "same_screen" or "unchecked".
    checked_how: str = "unchecked"
    fields_intended: int = 0
    fields_read: int = 0
    fields_matched: int = 0
    #: The form closed after the save (None: not observed).
    left_edit_mode: Optional[bool] = None
    #: An error was shown after the save (None: not observed).
    error_shown: Optional[bool] = None
    #: The only sign of the save was a banner (None: not observed).
    banner_only: Optional[bool] = None
    #: The record was opened again and read.
    reopened: bool = False

    @property
    def screen_ok(self) -> bool:
        """The save's own screen looked right: the form closed, no error."""

        return self.left_edit_mode is True and self.error_shown is False

    @property
    def reopened_ok(self) -> bool:
        return (
            self.reopened
            and self.checked_how == "reopened"
            and self.fields_intended > 0
            and self.fields_matched == self.fields_intended
        )


def _plain_recording(src: Path, out: Path) -> None:
    """A copy of the recording ``src`` without system-of-record snapshots."""

    from openadapt_flow import sealed_set

    shutil.rmtree(out, ignore_errors=True)
    (out / "frames").mkdir(parents=True)
    (out / "meta.json").write_text(sealed_set.read_text(src / "meta.json"))
    lines = []
    for line in sealed_set.read_text(src / "events.jsonl").splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        for key in _SOR_KEYS:
            event.pop(key, None)
        lines.append(json.dumps(event))
    (out / "events.jsonl").write_text("\n".join(lines) + "\n")
    for frame in (src / "frames").iterdir():
        name = frame.name[: -len(".enc")] if frame.name.endswith(".enc") else frame.name
        (out / "frames" / name).write_bytes(
            sealed_set.read_bytes(src / "frames" / name)
        )


def compile_checked(
    recording: Path, bundle: Path, name: str, **compile_options: Any
) -> Any:
    """Compile ``recording`` into a program whose save is checked on screen.

    Returns the certified workflow. Raises :class:`ScreenCheckError` when the
    program has no single save with an on-screen check, or when it is not
    certified under :data:`SCREEN_POLICY`. ``compile_options`` go to the
    compiler unchanged (the quickstart passes its ``reproducible_seed``).
    """

    from openadapt_flow.compiler import compile_recording
    from openadapt_flow.policy import evaluate_policy, load_policy

    plain = recording.parent / f"{recording.name}-for-compile"
    _plain_recording(recording, plain)
    try:
        workflow = compile_recording(
            plain,
            bundle,
            name=name,
            mine_effects=True,
            bind_effect_params=True,
            **compile_options,
        )
    finally:
        shutil.rmtree(plain, ignore_errors=True)
    # The quickstart acts as the person who reviews the program: it keeps the
    # check on the save and drops the read-backs the compiler hung on
    # navigation clicks (reversible steps). Nobody admitted those, and the
    # runtime refuses to run with them. The save's own check is untouched.
    for step in workflow.steps:
        if step.risk != "irreversible":
            step.effects = []
    workflow.save(bundle)  # re-seals the manifest, as `check admit` does
    saves = [s for s in workflow.steps if s.risk == "irreversible" and s.effects]
    if len(saves) != 1:
        raise ScreenCheckError(
            "expected exactly one save with a check; observed "
            f"{[step.id for step in saves]}"
        )
    if any(effect.readback is None for effect in saves[0].effects):
        raise ScreenCheckError("the save's check does not read the screen")
    report = evaluate_policy(
        workflow,
        load_policy(SCREEN_POLICY),
        require_current_risk_certification=True,
    )
    if not report.passed:
        raise ScreenCheckError(
            f"the program is NOT certified under {SCREEN_POLICY!r}:\n{report.render()}"
        )
    return workflow


def run_checked(
    *,
    base_url: str,
    workflow: Any,
    bundle_dir: Path,
    run_dir: Path,
    params: Optional[dict[str, str]],
    entry_query: str = CLEAN_ENTRY,
    visible: bool = False,
    reset: bool = True,
    ledger: Any = None,
    idempotency_key: Optional[str] = None,
    approval_source: str = "openadapt-flow-tutorial",
) -> Any:
    """Run the program once through the run gate; return the engine's report.

    Refused, before anything runs, on a Flow that can't mark the run synthetic
    (:func:`flow_marks_synthetic_runs`): no unmarked report is ever saved.
    """

    if not flow_marks_synthetic_runs():
        raise ScreenCheckError(
            "this quickstart needs a newer openadapt-flow, one that marks a run "
            "on its synthetic app. Upgrade it (pip install -U openadapt-flow) "
            "and run this again. Nothing ran."
        )
    from openadapt_flow.backends.playwright_backend import PlaywrightBackend
    from openadapt_flow.deployment import DeploymentConfig, PolicySection
    from openadapt_flow.execution_profiles import (
        ExecutionProfile,
        execution_profile_contract,
    )
    from openadapt_flow.run_gate import build_runtime_authorization, evaluate_run_gate
    from openadapt_flow.runtime import Replayer
    from openadapt_flow.runtime.effects.onscreen import OnScreenReadbackVerifier

    base = base_url.rstrip("/")
    if reset:
        from openadapt_flow.tutorial import _http_json

        # A fresh copy of the clinic app for this run.
        _http_json(f"{base}/api/reset", method="POST", body={})
    entry_url = f"{base}/{entry_query}"
    verifier = OnScreenReadbackVerifier()
    gate = evaluate_run_gate(
        workflow,
        bundle_dir=bundle_dir,
        deployment=DeploymentConfig(policy=PolicySection(policy=SCREEN_POLICY)),
        effect_verifier=verifier,
        profile_contract=execution_profile_contract(ExecutionProfile.STANDARD),
        effective_durable=True,
        effective_require_settled=True,
    )
    if not gate.passed:
        raise ScreenCheckError(
            f"the standard run gate refused the program; nothing ran:\n{gate.render()}"
        )
    replay_params = {
        **{str(k): str(v) for k, v in (getattr(workflow, "params", {}) or {}).items()},
        **(params or {}),
    }
    authorization = build_runtime_authorization(
        workflow, gate, approval_source=approval_source, params=replay_params
    )
    extra: dict[str, Any] = {}
    if ledger is not None:
        extra["idempotency_key"] = idempotency_key
    backend, close = PlaywrightBackend.launch(entry_url, headless=not visible)
    verifier.bind_backend(backend)
    try:
        replayer = Replayer(
            backend,
            effect_verifier=verifier,
            governed_authorization=authorization,
            durable=True,
            require_settled=True,
            **({"idempotency_ledger": ledger} if ledger is not None else {}),
        )
        # The clinic app is synthetic: the report says so (``synthetic_app``),
        # so only the demo key ever signs it. A plain attribute, so a Flow
        # without the field ignores it rather than failing to import.
        replayer.synthetic_app = True
        return replayer.run(
            workflow.model_copy(deep=True),
            params=replay_params,
            bundle_dir=bundle_dir,
            run_dir=run_dir,
            execution_target_kind="web",
            execution_origin=base,
            execution_entry_url=entry_url,
            **extra,
        )
    finally:
        close()


def read_report(run_dir: Path) -> dict[str, Any]:
    """The run's ``report.json``, encrypted or not; empty when unreadable."""

    from openadapt_flow import sealed_set

    try:
        return json.loads(sealed_set.read_text(run_dir / "report.json"))
    except (OSError, ValueError, sealed_set.SealedSetError):
        return {}


def _flag(value: Any) -> Optional[bool]:
    """A flag the run observed (True or False), else None."""

    return value if isinstance(value, bool) else None


def screen_check(report: dict[str, Any]) -> ScreenCheck:
    """The save's check, as the run's report records it."""

    readback = report.get("readback") or {}
    saves = readback.get("saves") or []
    if not saves:
        return ScreenCheck()
    save = saves[0]
    raw = save.get("screen_check") or {}
    return ScreenCheck(
        checked_how=str(save.get("checked_how") or "unchecked"),
        fields_intended=int(raw.get("fields_intended") or 0),
        fields_read=int(raw.get("fields_read") or 0),
        fields_matched=int(raw.get("fields_matched") or 0),
        left_edit_mode=_flag(raw.get("left_edit_mode")),
        error_shown=_flag(raw.get("error_shown")),
        banner_only=_flag(raw.get("banner_only")),
        reopened=raw.get("reopened") is True,
    )


def all_saves_reopened(report: dict[str, Any]) -> bool:
    """True when every save in the report was checked by reopening its record."""

    saves = (report.get("readback") or {}).get("saves") or []
    return bool(saves) and all(
        str(save.get("checked_how")) == "reopened" for save in saves
    )


def escalated(run_dir: Path) -> bool:
    """True when the run left a decision for a person (a pending escalation)."""

    return any(run_dir.glob("pending_escalation.json*"))


def chart_copies(base_url: str, note: str, patient: str = "p1") -> Optional[int]:
    """How many encounters on the patient's chart show ``note``, read on screen.

    Opens the chart in a new browser page, the way a person reopens it, and
    reads each listed encounter's text. None when the chart can't be read.
    """

    from openadapt_flow.backends.playwright_backend import PlaywrightBackend
    from playwright.sync_api import Error as PlaywrightError

    url = f"{base_url.rstrip('/')}/?fault=ok#patient/{patient}"
    try:
        backend, close = PlaywrightBackend.launch(url, headless=True)
        try:
            page = backend.page
            # The chart reloads its saved encounters after the page loads.
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(200)
            items = page.locator("#encounter-list li").all_inner_texts()
        finally:
            close()
    except (PlaywrightError, OSError, RuntimeError):
        return None  # an unread chart is reported as unread
    wanted = f"Note: {note}"
    return sum(1 for text in items if wanted in " ".join(text.split()))


__all__ = [
    "CLEAN_ENTRY",
    "LOOKS_FINE_ENTRY",
    "SCREEN_POLICY",
    "ScreenCheck",
    "ScreenCheckError",
    "flow_marks_synthetic_runs",
    "all_saves_reopened",
    "chart_copies",
    "compile_checked",
    "escalated",
    "read_report",
    "run_checked",
    "screen_check",
]
