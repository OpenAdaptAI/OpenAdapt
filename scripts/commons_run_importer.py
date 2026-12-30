#!/usr/bin/env python3
"""Zero-code run importer for OpenAdapt Commons (commons.run_evidence/1.0).

Turns real agent runs (without contributor-written Python) into canonical
run evidence records with an explicit 3-way verdict:
  verified | wrong | undecided

Supported zero-code inputs:
  1. openadapt.case-card/v1 bundles (matches openadapt/diff_card.py & openadapt-web /commons/case)
  2. OSWorld / public benchmark run directories (traj.jsonl + task JSON + screenshots)
  3. Live web portal reopen via read_web_portal_reopen or Playwright fresh context

Disputed or undecided runs export directly to scrubbed openadapt.case-card/v1
bundles accepted by https://openadapt.ai/commons/case.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Allow running directly as `python3 scripts/commons_run_importer.py` without PYTHONPATH=.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from openadapt.diff_scrub import REDACTED, WITHHELD, refuse_or_scrub_text
from scripts.commons_operation_verifier import (
    read_web_portal_reopen,
    verify_operation,
)

RUN_EVIDENCE_SCHEMA = "commons.run_evidence/1.0"
CASE_CARD_SCHEMA = "openadapt.case-card/v1"
COMMONS_CASE_URL = "https://openadapt.ai/commons/case"


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _deterministic_evidence_sha256(record: dict[str, Any]) -> str:
    """Hash canonical evidence fields (excluding imported_at & evidence_sha256)."""
    clean = {k: v for k, v in record.items() if k not in ("imported_at", "evidence_sha256")}
    raw = json.dumps(clean, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _normalize_claim(raw: Any) -> str:
    if isinstance(raw, bool):
        return "pass" if raw else "fail"
    if raw is None:
        return "unknown"
    s = str(raw).strip().lower()
    if s in ("pass", "passed", "true", "verified", "success", "succeeded", "1", "1.0"):
        return "pass"
    if s in ("fail", "failed", "false", "wrong", "error", "0", "0.0"):
        return "fail"
    return "unknown"


def _is_disagreement(claim: str, verdict: str) -> bool:
    return (claim == "pass" and verdict == "wrong") or (claim == "fail" and verdict == "verified")


def _strip_internal_flags(reopen_ev: Any) -> dict[str, Any] | None:
    """Untrusted JSON inputs can never assert in-process live capture."""
    if not isinstance(reopen_ev, dict):
        return None
    sanitized = {k: v for k, v in reopen_ev.items() if k != "_in_process_capture"}
    if sanitized.get("verification_backend") == "live_fresh_session":
        sanitized["verification_backend"] = "contributor_reported"
    return sanitized


def import_case_card_bundle(
    payload: dict[str, Any],
    *,
    contract: dict[str, Any] | None = None,
    require_live_app: bool = False,
) -> list[dict[str, Any]]:
    """Import an openadapt.case-card/v1 bundle (cards[]) or single run report."""
    if not isinstance(payload, dict):
        raise ValueError("Case bundle payload must be a JSON object")

    if isinstance(payload.get("cards"), list):
        cards = payload["cards"]
    elif isinstance(payload.get("cases"), list):
        cards = payload["cases"]
    else:
        cards = [payload]

    imported: list[dict[str, Any]] = []
    for idx, card in enumerate(cards):
        if not isinstance(card, dict):
            continue
        run_id = str(card.get("run_id") or card.get("id") or card.get("title") or f"case-{idx + 1}")
        task_prompt = str(card.get("title") or card.get("task") or card.get("instruction") or "")
        app_name = str(card.get("app") or card.get("app_surface") or "unknown")
        # In openadapt.case-card/v1, `grade` is pass/fail/none and `claim` is text.
        raw_claim = card.get("agent_claim") if "agent_claim" in card else (
            card.get("claimed_outcome") if "claimed_outcome" in card else card.get("grade")
        )
        agent_claim = _normalize_claim(raw_claim)
        reopen_ev = _strip_internal_flags(card.get("reopen_evidence"))

        if contract is not None:
            v = verify_operation(contract, reopen_ev, require_live_app=require_live_app)
            verdict = v.verdict
            reasons = v.reasons
            backend = v.verification_backend
            cid = v.contract_id
            csha = v.contract_sha256
            needs_so = v.needs_second_opinion or _is_disagreement(agent_claim, verdict)
        else:
            verdict = "undecided"
            reasons = ["Imported without a declarative operation contract; queued for review."]
            backend = str((reopen_ev or {}).get("verification_backend", "contributor_reported"))
            cid = ""
            csha = ""
            needs_so = True

        record: dict[str, Any] = {
            "schema_version": RUN_EVIDENCE_SCHEMA,
            "imported_at": _utc_now(),
            "run_id": run_id,
            "source": str(card.get("source") or "case_card"),
            "app": app_name,
            "task_prompt": task_prompt,
            "agent_claim": agent_claim,
            "agent_claim_text": str(card.get("claim") or ""),
            "observed_record_summary": str(card.get("record") or ""),
            "contract_id": cid,
            "contract_sha256": csha,
            "verification_backend": backend,
            "reopen_evidence": reopen_ev,
            "verdict": verdict,
            "reasons": reasons,
            "needs_second_opinion": needs_so,
        }
        record["evidence_sha256"] = _deterministic_evidence_sha256(record)
        imported.append(record)
    return imported


def import_osworld_run(
    run_dir: str | Path,
    *,
    task_json: dict[str, Any],
    agent_name: str,
    benchmark_score: float,
    agent_claim: str = "unknown",
    contract: dict[str, Any] | None = None,
    reopen_evidence: dict[str, Any] | None = None,
    require_live_app: bool = False,
) -> dict[str, Any]:
    """Import an OSWorld trajectory directory (traj.jsonl + screenshots) safely."""
    rdir = Path(run_dir)
    traj_path = rdir / "traj.jsonl"
    steps: list[dict[str, Any]] = []
    malformed_lines = 0
    if traj_path.is_file():
        for line in traj_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                steps.append(json.loads(line))
            except json.JSONDecodeError:
                malformed_lines += 1

    screenshots = sorted(p.name for p in rdir.glob("*.png"))
    norm_claim = _normalize_claim(agent_claim)
    benchmark_outcome = "pass" if benchmark_score >= 1.0 else "fail"
    sanitized_ev = _strip_internal_flags(reopen_evidence)

    if contract is not None:
        v = verify_operation(contract, sanitized_ev, require_live_app=require_live_app)
        verdict = v.verdict
        reasons = list(v.reasons)
        backend = v.verification_backend
        cid = v.contract_id
        csha = v.contract_sha256
        needs_so = v.needs_second_opinion or _is_disagreement(benchmark_outcome, verdict) or _is_disagreement(norm_claim, verdict)
    else:
        verdict = "undecided"
        reasons = ["Screenshots and traj.jsonl imported; no reopen verification contract provided."]
        backend = "none"
        cid = ""
        csha = ""
        needs_so = True

    if malformed_lines:
        reasons.append(f"Ignored {malformed_lines} malformed JSON line(s) in traj.jsonl.")

    record: dict[str, Any] = {
        "schema_version": RUN_EVIDENCE_SCHEMA,
        "imported_at": _utc_now(),
        "run_id": f"osworld:{agent_name}:{task_json.get('id', rdir.name)}",
        "source": "osworld",
        "app": str(task_json.get("domain") or "desktop_app"),
        "task_prompt": str(task_json.get("instruction") or ""),
        "agent_claim": norm_claim,
        "benchmark_score": benchmark_score,
        "benchmark_outcome": benchmark_outcome,
        "step_count": len(steps),
        "screenshots": screenshots,
        "contract_id": cid,
        "contract_sha256": csha,
        "verification_backend": backend,
        "reopen_evidence": sanitized_ev,
        "verdict": verdict,
        "reasons": reasons,
        "needs_second_opinion": needs_so,
    }
    record["evidence_sha256"] = _deterministic_evidence_sha256(record)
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
    headers: dict[str, str] | None = None,
    auth: dict[str, str] | None = None,
    storage_state: str | Path | None = None,
    timeout_s: float = 10.0,
    allow_loopback: bool = False,
) -> dict[str, Any]:
    """Capture fresh-session reopen evidence from a web portal and verify it in-process."""
    if portal_map.get("reopen_backend") == "playwright":
        from scripts.commons_operation_verifier import read_playwright_portal_reopen

        reopen_ev = read_playwright_portal_reopen(
            reopen_url,
            portal_map,
            storage_state=storage_state,
            auth=auth,
            timeout_ms=int(timeout_s * 1000),
            allow_loopback=allow_loopback,
        )
    else:
        reopen_ev = read_web_portal_reopen(
            reopen_url,
            portal_map,
            headers=headers,
            timeout_s=timeout_s,
            allow_loopback=allow_loopback,
        )
    v = verify_operation(contract, reopen_ev, require_live_app=require_live_app)
    norm_claim = _normalize_claim(agent_claim)
    needs_so = v.needs_second_opinion or _is_disagreement(norm_claim, v.verdict)

    # Strip internal capture token before serializing out
    public_reopen_ev = {k: val for k, val in reopen_ev.items() if k != "_in_process_capture"}

    record: dict[str, Any] = {
        "schema_version": RUN_EVIDENCE_SCHEMA,
        "imported_at": _utc_now(),
        "run_id": run_id,
        "source": "live_reopen",
        "app": str(portal_map.get("portal_name", "web_portal")),
        "task_prompt": task_prompt,
        "agent_claim": norm_claim,
        "contract_id": v.contract_id,
        "contract_sha256": v.contract_sha256,
        "verification_backend": v.verification_backend,
        "app_version": v.app_version,
        "reopen_evidence": public_reopen_ev,
        "verdict": v.verdict,
        "reasons": v.reasons,
        "checked_fields": v.checked_fields,
        "needs_second_opinion": needs_so,
    }
    record["evidence_sha256"] = _deterministic_evidence_sha256(record)
    return record


def to_second_opinion_case_card(run_evidence: dict[str, Any] | list[dict[str, Any]]) -> dict[str, Any]:
    """Export one or more run evidence records to a scrubbed openadapt.case-card/v1 bundle."""
    records = run_evidence if isinstance(run_evidence, list) else [run_evidence]
    cards: list[dict[str, Any]] = []
    for rec in records:
        title_raw = str(rec.get("task_prompt") or rec.get("run_id") or "Agent run")
        app_raw = str(rec.get("app") or rec.get("source") or "App not recorded")
        claim_raw = str(
            rec.get("agent_claim_text")
            or f"Agent claim: {rec.get('agent_claim', 'unknown')}."
        )

        reopen_ev = rec.get("reopen_evidence") or {}
        fields = reopen_ev.get("fields") if isinstance(reopen_ev, dict) else None
        reasons = "; ".join(str(r) for r in (rec.get("reasons") or []))
        if isinstance(fields, dict) and fields:
            field_summary = ", ".join(f"{k}={v}" for k, v in list(fields.items())[:6])
            record_raw = f"Verdict: {rec.get('verdict', 'undecided')}. Reopened fields: {field_summary}. {reasons}"
        else:
            record_raw = f"Verdict: {rec.get('verdict', 'undecided')}. {reasons}"

        raw_fields = {
            "title": (title_raw, 90),
            "app": (app_raw, 60),
            "claim": (claim_raw, 240),
            "record": (record_raw, 240),
        }
        card: dict[str, Any] = {}
        scrubbed_any = False
        for key, (text, limit) in raw_fields.items():
            cleaned, scrubbed = refuse_or_scrub_text(text, limit)
            if not cleaned:
                cleaned, scrubbed = WITHHELD[:limit], True
            card[key] = cleaned
            scrubbed_any = scrubbed_any or scrubbed or (REDACTED in text)

        verdict = str(rec.get("verdict", "undecided"))
        card["grade"] = "pass" if verdict == "verified" else ("fail" if verdict == "wrong" else "none")
        card["scrubbed"] = scrubbed_any
        cards.append(card)

    return {
        "schema": CASE_CARD_SCHEMA,
        "commons_url": COMMONS_CASE_URL,
        "cards": cards,
    }


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(
        description="Zero-code run importer for OpenAdapt Commons.",
        allow_abbrev=False,
    )
    ap.add_argument("--case-bundle", help="Path to openadapt.case-card/v1 JSON file")
    ap.add_argument("--osworld-dir", help="Path to OSWorld run directory (traj.jsonl + screenshots)")
    ap.add_argument("--task-json", help="Path to OSWorld task JSON (required with --osworld-dir)")
    ap.add_argument("--agent", default="unknown_agent", help="Agent name (used with --osworld-dir)")
    ap.add_argument("--score", type=float, default=0.0, help="Benchmark score (used with --osworld-dir)")
    ap.add_argument("--live-url", help="Live web portal record URL to reopen in a fresh session")
    ap.add_argument("--portal", help="Portal key inside contract.portal_maps (used with --live-url)")
    ap.add_argument("--contract", help="Path to commons.operation_contract/1.0 JSON file")
    ap.add_argument("--require-live-app", action="store_true")
    ap.add_argument("--allow-loopback", action="store_true")
    ap.add_argument("--export-case-card", action="store_true", help="Emit openadapt.case-card/v1 bundle")
    args = ap.parse_args()

    contract_obj = json.loads(Path(args.contract).read_text(encoding="utf-8")) if args.contract else None
    results: list[dict[str, Any]] = []

    if args.case_bundle:
        bundle = json.loads(Path(args.case_bundle).read_text(encoding="utf-8"))
        results = import_case_card_bundle(bundle, contract=contract_obj, require_live_app=args.require_live_app)
    elif args.osworld_dir:
        if not args.task_json:
            ap.error("--task-json is required with --osworld-dir")
        tjson = json.loads(Path(args.task_json).read_text(encoding="utf-8"))
        results = [
            import_osworld_run(
                args.osworld_dir,
                task_json=tjson,
                agent_name=args.agent,
                benchmark_score=args.score,
                contract=contract_obj,
                require_live_app=args.require_live_app,
            )
        ]
    elif args.live_url:
        if not contract_obj or not args.portal:
            ap.error("--contract and --portal are required with --live-url")
        pmap = (contract_obj.get("portal_maps") or {}).get(args.portal)
        if not pmap:
            ap.error(f"Portal {args.portal!r} not found in contract.portal_maps")
        results = [
            import_live_portal_run(
                run_id=f"live:{args.portal}",
                task_prompt=str(contract_obj.get("description") or ""),
                reopen_url=args.live_url,
                portal_map=pmap,
                contract=contract_obj,
                require_live_app=args.require_live_app,
                allow_loopback=args.allow_loopback,
            )
        ]
    else:
        ap.error("Provide one of --case-bundle, --osworld-dir, or --live-url")

    if args.export_case_card and results:
        print(json.dumps(to_second_opinion_case_card(results), indent=2))
    else:
        print(json.dumps(results, indent=2))
