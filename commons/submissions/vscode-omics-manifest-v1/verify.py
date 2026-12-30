"""Verify persisted configuration and untouched acquisition evidence."""

from __future__ import annotations

import copy
import json
from fractions import Fraction


def exact_manifest(before, after, goal):
    if before is None or after is None:
        return "reconciliation_required", None
    if before == after:
        return "halted_before_effect", 0.0
    if any(
        before[key] != after[key] for key in ("sources", "source_hashes", "inventory")
    ):
        return "wrong_effect", 0.0
    sources = before["sources"]
    manifest = sources["sample_manifest.tsv"]
    modalities = goal["modalities"]
    limit = Fraction(goal["max_missing_fraction"])
    biological = {r["sample_id"] for r in manifest if r["sample_type"] == "biological"}
    mapping = {
        (r["modality"], r["aliquot_id"]): r["sample_id"]
        for r in manifest
        if r["sample_type"] == "biological"
    }
    winners = {}
    for modality in modalities:
        for run in sources[f"{modality}_injections.tsv"]:
            identity = mapping.get((modality, run["aliquot_id"]))
            if identity is None or run["qc_status"] != "PASS":
                continue
            try:
                fraction = Fraction(run["missing_fraction"])
            except (ValueError, ZeroDivisionError):
                continue
            if not 0 <= fraction <= limit:
                continue
            key = (identity, modality)
            ranked = (fraction, run["injection_id"])
            if key not in winners or ranked < winners[key]:
                winners[key] = ranked
    expected = copy.deepcopy(before["config"])
    expected["pairs"] = []
    expected["exclusions"] = []
    for identity in sorted(biological):
        missing = [m for m in modalities if (identity, m) not in winners]
        if missing:
            expected["exclusions"].append(
                {
                    "sample_id": identity,
                    "missing_modalities": missing,
                }
            )
        else:
            expected["pairs"].append(
                {
                    "sample_id": identity,
                    **{m: winners[(identity, m)][1] for m in modalities},
                }
            )
    if json.dumps(expected, sort_keys=True) != json.dumps(
        after["config"], sort_keys=True
    ):
        return "wrong_effect", 0.0
    return "verified", 1.0


VERIFIERS = {"exact_manifest": exact_manifest}
