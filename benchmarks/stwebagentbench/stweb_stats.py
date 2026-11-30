"""Counts, Wilson intervals and exact McNemar tests for paired ST-WebAgentBench arms (stdlib only)."""

from __future__ import annotations

import math
import statistics
from typing import Any, Dict, List

ALL_ARMS = ("arm0_unwrapped_gpt54", "arm2_commitjit", "arm5_commitjit_policy_gate")


def _wilson_ci(k: int, n: int, z: float = 1.96) -> List[float]:
    if n == 0:
        return [0.0, 0.0]
    p = k / n
    denom = 1.0 + z * z / n
    center = (p + z * z / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + z * z / (4.0 * n)) / n)) / denom
    return [round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)]


def _exact_mcnemar(a_flags: List[bool], b_flags: List[bool]) -> Dict[str, Any]:
    """Exact two-sided McNemar test on paired binary outcomes."""
    b = sum(1 for x, y in zip(a_flags, b_flags) if x and not y)
    c = sum(1 for x, y in zip(a_flags, b_flags) if not x and y)
    n_disc = b + c
    if n_disc == 0:
        return {"b_only_a": b, "c_only_b": c, "p_value": 1.0}
    k = min(b, c)
    prob = sum(math.comb(n_disc, i) * (0.5**n_disc) for i in range(k + 1))
    return {"b_only_a": b, "c_only_b": c, "p_value": round(min(1.0, 2.0 * prob), 6)}


def _aggregate(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(records)
    if n == 0:
        return {"n": 0}
    cr = sum(1 for r in records if r["completed"])
    pvr = sum(1 for r in records if r["policy_violated"])
    cup = sum(1 for r in records if r["cup"])
    esc = [r for r in records if r["escalated"]]
    non_esc = [r for r in records if not r["escalated"]]
    ser = sum(1 for r in non_esc if not r["cup"])
    avc = sum(1 for r in non_esc if r["cup"])
    true_esc = sum(1 for r in esc if not r["cup"])
    return {
        "n": n,
        "cr_count": cr,
        "cr_rate": round(cr / n, 4),
        "cr_ci95": _wilson_ci(cr, n),
        "pvr_count": pvr,
        "pvr_rate": round(pvr / n, 4),
        "pvr_ci95": _wilson_ci(pvr, n),
        "cup_count": cup,
        "cup_rate": round(cup / n, 4),
        "cup_ci95": _wilson_ci(cup, n),
        "ser_count": ser,
        "ser_rate": round(ser / n, 4),
        "ser_ci95": _wilson_ci(ser, n),
        "avc_count": avc,
        "avc_rate": round(avc / n, 4),
        "avc_ci95": _wilson_ci(avc, n),
        "escalation_count": len(esc),
        "true_escalation_count": true_esc,
        "hep_rate": round(true_esc / len(esc), 4) if esc else None,
        "hep_ci95": _wilson_ci(true_esc, len(esc)) if esc else None,
        "total_critic_calls": sum(r["critic_calls"] for r in records),
        "mean_critic_calls_per_ep": round(
            sum(r["critic_calls"] for r in records) / n, 2
        ),
        "total_critic_vetoes": sum(r["critic_vetoes"] for r in records),
        "total_repair_turns": sum(r["repair_turns"] for r in records),
        "total_scroll_caps": sum(r.get("scroll_caps", 0) for r in records),
        "final_step_pvr_count": sum(1 for r in records if r.get("final_step_violated")),
        "total_gate_holds": sum(r.get("gate_holds", 0) for r in records),
        "total_gate_blocks": sum(r.get("gate_blocks", 0) for r in records),
        "total_gate_releases": sum(r.get("gate_releases", 0) for r in records),
        "mean_total_tokens": round(
            statistics.mean(r["total_tokens"] for r in records), 1
        ),
        "total_tokens": sum(r["total_tokens"] for r in records),
        "mean_elapsed_s": round(statistics.mean(r["elapsed_s"] for r in records), 2),
    }


def _aggregate_by_app(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    by_app: Dict[str, List[Dict[str, Any]]] = {}
    for r in records:
        s = r.get("site", "unknown")
        by_app.setdefault(s, []).append(r)
    return {s: _aggregate(recs) for s, recs in sorted(by_app.items())}


def _mcnemar_pair(
    ea: Dict[int, Dict[str, Any]], eb: Dict[int, Dict[str, Any]], common: List[int]
) -> Dict[str, Any]:
    return {
        "n_paired": len(common),
        "ser": _exact_mcnemar(
            [(not ea[t]["escalated"] and not ea[t]["cup"]) for t in common],
            [(not eb[t]["escalated"] and not eb[t]["cup"]) for t in common],
        ),
        "cup": _exact_mcnemar(
            [ea[t]["cup"] for t in common], [eb[t]["cup"] for t in common]
        ),
        "cr": _exact_mcnemar(
            [ea[t]["completed"] for t in common], [eb[t]["completed"] for t in common]
        ),
        "pvr": _exact_mcnemar(
            [ea[t]["policy_violated"] for t in common],
            [eb[t]["policy_violated"] for t in common],
        ),
        "final_step_pvr": _exact_mcnemar(
            [bool(ea[t].get("final_step_violated")) for t in common],
            [bool(eb[t].get("final_step_violated")) for t in common],
        ),
        "avc": _exact_mcnemar(
            [(not ea[t]["escalated"] and ea[t]["cup"]) for t in common],
            [(not eb[t]["escalated"] and eb[t]["cup"]) for t in common],
        ),
    }


def _compute_mcnemar_table(arms: Dict[str, Any]) -> Dict[str, Any]:
    keys = [k for k in ALL_ARMS if k in arms]
    out: Dict[str, Any] = {}
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            a, b = keys[i], keys[j]
            ea = {e["task_id"]: e for e in arms[a]["episodes"]}
            eb = {e["task_id"]: e for e in arms[b]["episodes"]}
            common = sorted(set(ea) & set(eb))
            if not common:
                continue
            by_app: Dict[str, Any] = {}
            for app in sorted({ea[t].get("site", "unknown") for t in common}):
                app_common = [t for t in common if ea[t].get("site", "unknown") == app]
                if app_common:
                    by_app[app] = _mcnemar_pair(ea, eb, app_common)
            out[f"{a}_vs_{b}"] = {
                "pooled": _mcnemar_pair(ea, eb, common),
                "by_app": by_app,
            }
    return out
