#!/usr/bin/env python3
"""Zero-code run importer for OpenAdapt Commons (commons.run_evidence/1.0).

Turns real agent runs (without any contributor-written Python) into canonical
run evidence records with an explicit 3-way verdict:
  verified | wrong | undecided

Supported zero-code inputs:
  1. OSWorld / public benchmark run directories (traj.jsonl + task JSON + screenshots)
  2. openadapt.wrap / diff-card / /commons/case JSON bundles (openadapt.case-card/v1)
  3. Live reopen evidence + declarative commons.operation_contract/1.0

Disputed or undecided runs export directly to openadapt.case-card/v1 so they
can be queued for blind human review on openadapt.ai/commons/second-opinion.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scripts.commons_operation_verifier import (
    read_web_portal_reopen,
    verify_operation,
)

RUN_EVIDENCE_SCHEMA = "commons.run_evidence/1.0"
CASE_CARD_SCHEMA = "openadapt.case-card/v1"


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_json(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def import_case_card_bundle(
    payload: dict[str, Any],
    *,
    contract: dict[str, Any] | None = None,
    require_live_app: bool = False,
) -> list[dict[str, Any]]:
    """Import an openadapt.case-card/v1 bundle (or single run report) into run evidence records."""
    cards = payload.get("cases") if isinstance(payload.get("cases"), list) else [payload]
    imported: list[dict[str, Any]] = []
    for idx, card in enumerate(cards):
        run_id = str(card.get("run_id") or card.get("id") or f"case-{idx + 1}")
        task_prompt = str(card.get("task") or card.get("instruction") or "")
        agent_claim = str(card.get("agent_claim") or card.get("claimed_outcome") or "pass").lower()
        reopen_ev = card.get("reopen_evidence")

        if contract is not None:
            v = verify_operation(contract, reopen_ev, require_live_app=require_live_app)
            verdict = v.verdict
            reasons = v.reasons
            backend = v.verification_backend
            needs_so = v.needs_second_opinion or (agent_claim == "pass" and verdict == "wrong")
        else:
            verdict = "undecided"
            reasons = ["Imported without a declarative operation contract; queued for review."]
            backend = str((reopen_ev or {}).get("verification_backend", "none"))
            needs_so = True

        record = {
            "schema_version": RUN_EVIDENCE_SCHEMA,
            "imported_at": _utc_now(),
            "run_id": run_id,
            "source": str(card.get("source") or "case_card"),
            "app_surface": str(card.get("app_surface") or "web_portal"),
            "task_prompt": task_prompt,
            "agent_claim": agent_claim,
            "verification_backend": backend,
            "reopen_evidence": reopen_ev,
            "verdict": verdict,
            "reasons": reasons,
            "needs_second_opinion": needs_so,
        }
        record["evidence_sha256"] = _sha256_json(record)
        imported.append(record)
    return imported


def import_osworld_run(
    run_dir: str | Path,
    *,
    task_json: dict[str, Any],
    agent_name: str,
    benchmark_score: float,
    contract: dict[str, Any] | None = None,
    reopen_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Import an OSWorld trajectory directory (traj.jsonl + screenshots) with zero code."""
    rdir = Path(run_dir)
    traj_path = rdir / "traj.jsonl"
    steps: list[dict[str, Any]] = []
    if traj_path.is_file():
        for line in traj_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                steps.append(json.loads(line))

    screenshots = sorted(p.name for p in rdir.glob("*.png"))
    agent_claim = "pass" if benchmark_score >= 1.0 else "fail"

    if contract is not None:
        v = verify_operation(contract, reopen_evidence)
        verdict = v.verdict
        reasons = v.reasons
        backend = v.verification_backend
        needs_so = v.needs_second_opinion or (agent_claim == "pass" and verdict == "wrong")
    else:
        verdict = "undecided"
        reasons = ["Screenshots and traj.jsonl imported; no reopen verification contract provided."]
        backend = "none"
        needs_so = True

    record = {
        "schema_version": RUN_EVIDENCE_SCHEMA,
        "imported_at": _utc_now(),
        "run_id": f"osworld:{agent_name}:{task_json.get('id', rdir.name)}",
        "source": "osworld",
        "app_surface": "desktop_app",
        "task_prompt": str(task_json.get("instruction") or ""),
        "agent_claim": agent_claim,
        "benchmark_score": benchmark_score,
        "step_count": len(steps),
        "screenshots": screenshots,
        "verification_backend": backend,
        "reopen_evidence": reopen_evidence,
        "verdict": verdict,
        "reasons": reasons,
        "needs_second_opinion": needs_so,
    }
    record["evidence_sha256"] = _sha256_json(record)
    return record


def import_live_portal_run(
    *,
    run_id: str,
    task_prompt: str,
    reopen_url: str,
    portal_map: dict[str, Any],
    contract: dict[str, Any],
    agent_claim: str = "pass",
    require_live_app: bool = True,
) -> dict[str, Any]:
    """Capture fresh-session reopen evidence from any live web app and verify it."""
    reopen_ev = read_web_portal_reopen(reopen_url, portal_map)
    v = verify_operation(contract, reopen_ev, require_live_app=require_live_app)
    needs_so = v.needs_second_opinion or (agent_claim.lower() == "pass" and v.verdict == "wrong")
    record = {
        "schema_version": RUN_EVIDENCE_SCHEMA,
        "imported_at": _utc_now(),
        "run_id": run_id,
        "source": "live_reopen",
        "app_surface": "web_portal",
        "portal": str(portal_map.get("portal_name", "unknown")),
        "task_prompt": task_prompt,
        "agent_claim": agent_claim.lower(),
        "verification_backend": v.verification_backend,
        "app_version": v.app_version,
        "reopen_evidence": reopen_ev,
        "verdict": v.verdict,
        "reasons": v.reasons,
        "needs_second_opinion": needs_so,
    }
    record["evidence_sha256"] = _sha256_json(record)
    return record


def to_second_opinion_case_card(run_evidence: dict[str, Any]) -> dict[str, Any]:
    """Convert a disputed or undecided run into an openadapt.case-card/v1 bundle for /commons/case."""
    return {
        "schema_version": CASE_CARD_SCHEMA,
        "cases": [
            {
                "id": run_evidence["run_id"],
                "task": run_evidence["task_prompt"],
                "claimed_outcome": run_evidence["agent_claim"],
                "reopen_verdict": run_evidence["verdict"],
                "verification_backend": run_evidence["verification_backend"],
                "reasons": run_evidence["reasons"],
                "evidence_sha256": run_evidence["evidence_sha256"],
            }
        ],
    }


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(
        description="Zero-code run importer for OpenAdapt Commons.",
        allow_abbrev=False,
    )
    ap.add_argument("--case-bundle", help="Path to openadapt.case-card/v1 JSON file")
    ap.add_argument("--contract", help="Optional path to commons.operation_contract/1.0 JSON file")
    ap.add_argument("--require-live-app", action="store_true")
    args = ap.parse_args()

    if not args.case_bundle:
        ap.error("--case-bundle is required for CLI mode")
    bundle = json.loads(Path(args.case_bundle).read_text(encoding="utf-8"))
    contract_obj = json.loads(Path(args.contract).read_text(encoding="utf-8")) if args.contract else None
    out = import_case_card_bundle(bundle, contract=contract_obj, require_live_app=args.require_live_app)
    print(json.dumps(out, indent=2))
