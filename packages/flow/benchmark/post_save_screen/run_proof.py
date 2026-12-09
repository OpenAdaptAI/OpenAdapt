"""Prove the post-save screen check on a real headless run.

The quickstart's MockMed task, compiled the way a customer without database
access gets it: the recording keeps no system-of-record snapshots, so the
compiler mines an on-screen read-back for the save instead of a database
check, and the run uses no effect verifier. The run then signs its receipt.

Usage (from packages/flow)::

    python benchmark/post_save_screen/run_proof.py OUT_DIR [--fault ok|timeout]

``--fault ok`` is the clean save. ``--fault timeout`` makes MockMed show
"Save timed out" with the form still open; its receipt must not be VERIFIED.
Writes OUT_DIR/run-<fault>-<time>/receipt.json and prints the receipt's outcome, word and
basis. Synthetic data only; needs a local Chromium for Playwright.
"""

from __future__ import annotations

import argparse
import base64
import json
import shutil
import time
from pathlib import Path
from typing import Any

from openadapt_flow import sealed_set

SAVE_STEP_EFFECT = "SAME-SURFACE on-screen read-back"


def _no_db_recording(src: Path, out: Path) -> None:
    """A copy of ``src`` without system-of-record snapshots."""

    shutil.rmtree(out, ignore_errors=True)
    (out / "frames").mkdir(parents=True)
    (out / "meta.json").write_text(sealed_set.read_text(src / "meta.json"))
    lines = []
    for line in sealed_set.read_text(src / "events.jsonl").splitlines():
        event = json.loads(line)
        for key in ("sor_before", "sor_after", "sor_t_before", "sor_t_after"):
            event.pop(key, None)
        lines.append(json.dumps(event))
    (out / "events.jsonl").write_text("\n".join(lines) + "\n")
    for frame in (src / "frames").iterdir():
        name = frame.name[: -len(".enc")] if frame.name.endswith(".enc") else frame.name
        (out / "frames" / name).write_bytes(
            sealed_set.read_bytes(src / "frames" / name)
        )


def _receipt_summary(run_dir: Path) -> dict[str, Any]:
    envelope = json.loads((run_dir / "receipt.json").read_text())
    predicate = json.loads(base64.b64decode(envelope["payload"]))["predicate"]
    scope = predicate.get("evidence_scope") or {}
    report = json.loads(sealed_set.read_text(run_dir / "report.json"))
    return {
        "outcome": predicate["outcome"],
        "reason_code": predicate.get("reason_code"),
        "word": scope.get("word"),
        "basis": scope.get("basis"),
        "check_level": scope.get("check_level"),
        "readback": report.get("readback"),
        "execution_outcome": report.get("execution_outcome"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("out", type=Path)
    parser.add_argument("--fault", default="ok", choices=("ok", "timeout", "partial"))
    parser.add_argument(
        "--profile", default="standard", choices=("standard", "regulated")
    )
    args = parser.parse_args()
    out: Path = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)

    from openadapt_flow.backends.playwright_backend import PlaywrightBackend
    from openadapt_flow.compiler import compile_recording
    from openadapt_flow.deployment import DeploymentConfig, PolicySection
    from openadapt_flow.execution_profiles import (
        ExecutionProfile,
        execution_profile_contract,
    )
    from openadapt_flow.mockmed.fault_server import serve
    from openadapt_flow.receipt_record import write_receipt_record
    from openadapt_flow.run_gate import build_runtime_authorization, evaluate_run_gate
    from openadapt_flow.runtime import Replayer
    from openadapt_flow.tutorial import record_tutorial

    base_url, _db, stop = serve(port=0)
    try:
        recording = out / "recording"
        if not recording.exists():
            record_tutorial(base_url, recording, headed=False)
        plain = out / "recording-no-db"
        _no_db_recording(recording, plain)
        bundle = out / "bundle"
        shutil.rmtree(bundle, ignore_errors=True)
        workflow = compile_recording(
            plain,
            bundle,
            name="mockmed-triage-screen-check",
            mine_effects=True,
            bind_effect_params=True,
        )
        # The person reviewing the program keeps the checks on the save and
        # drops the ones the compiler hung on navigation clicks (reversible
        # steps): those are demonstrated read-backs nobody admitted, and the
        # runtime refuses to run with them. The save's own check is untouched.
        for step in workflow.steps:
            if step.risk != "irreversible":
                step.effects = []
            print(
                step.id,
                step.action.value,
                step.risk,
                [e.probe[:60] for e in step.effects],
            )
        workflow.save(bundle)  # re-seals the manifest, as `check admit` does
        entry = f"{base_url.rstrip('/')}/?fault={args.fault}#tasks"
        run_dir = out / f"run-{args.fault}-{args.profile}-{int(time.time())}"
        # The same gate the quickstart runs through. The verifier is the
        # on-screen read-back (no database, no API): the save's own check.
        # Policy "permissive": the strict packs (clinical-write, record-write)
        # require a database effect and an idempotency key, which a customer
        # without database access can't provide.
        from openadapt_flow.runtime.effects.onscreen import OnScreenReadbackVerifier

        verifier = OnScreenReadbackVerifier()
        gate = evaluate_run_gate(
            workflow,
            bundle_dir=bundle,
            deployment=DeploymentConfig(policy=PolicySection(policy="permissive")),
            effect_verifier=verifier,
            profile_contract=execution_profile_contract(ExecutionProfile(args.profile)),
            effective_durable=True,
            effective_require_settled=True,
        )
        if not gate.passed:
            print(gate.render())
            return 1
        authorization = build_runtime_authorization(
            workflow, gate, approval_source="post-save-screen-proof"
        )
        backend, close = PlaywrightBackend.launch(entry, headless=True)
        verifier.bind_backend(backend)
        try:
            replayer = Replayer(
                backend,
                effect_verifier=verifier,
                governed_authorization=authorization,
                durable=True,
                require_settled=True,
            )
            # The benchmark app is synthetic: its report says so from the first
            # write, so only the demo key signs it, never the Seal key.
            replayer.synthetic_app = True
            report = replayer.run(
                workflow.model_copy(deep=True),
                params=None,
                bundle_dir=bundle,
                run_dir=run_dir,
                execution_target_kind="web",
                execution_origin=base_url.rstrip("/"),
                execution_entry_url=entry,
            )
        finally:
            close()
        print(
            "run success:",
            getattr(report, "success", None),
            getattr(report, "halt_reason", None),
        )
        # The benchmark app is synthetic: the demo key signs, not the Seal key.
        write_receipt_record(run_dir, synthetic=True)
        summary = _receipt_summary(run_dir)
        print(json.dumps(summary, indent=2))
        (out / f"summary-{args.fault}-{args.profile}.json").write_text(
            json.dumps(summary, indent=2) + "\n"
        )
    finally:
        stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
