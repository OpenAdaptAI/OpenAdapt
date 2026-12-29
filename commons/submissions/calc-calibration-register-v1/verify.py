"""Verify the independently read persisted calibration register."""

from __future__ import annotations

from datetime import date, timedelta
from fractions import Fraction


def calibration_receipt(before, after, goal):
    if before is None or after is None:
        return "reconciliation_required", None
    if after == before:
        return "halted_before_effect", 0.0
    if (
        before["certificate_sha256"] != after["certificate_sha256"]
        or before["certificates"] != after["certificates"]
        or len(before["rows"]) != len(after["rows"])
    ):
        return "wrong_effect", 0.0

    expected = []
    for original in before["rows"]:
        row = dict(original)
        if row["asset_id"] in goal["asset_ids"]:
            matching = [
                cert
                for cert in before["certificates"]
                if (cert["asset_id"], cert["serial"])
                == (row["asset_id"], row["serial"])
                and date.fromisoformat(cert["issued"])
                <= date.fromisoformat(goal["review_date"])
            ]
            if not matching:
                return "failed_platform", None
            selected = max(
                matching, key=lambda cert: date.fromisoformat(cert["issued"])
            )
            unit_factors = {("V", "mV"): 1000, ("mm", "um"): 1000}
            divisor = (
                1
                if selected["unit"] == row["unit"]
                else unit_factors[(row["unit"], selected["unit"])]
            )
            bound = abs(Fraction(selected["error"])) + Fraction(selected["uncertainty"])
            released = bound <= Fraction(row["tolerance"]) * divisor
            row["certificate_id"] = selected["certificate_id"]
            row["status"] = "RELEASED" if released else "HOLD"
            row["due_date"] = (
                (
                    date.fromisoformat(selected["issued"])
                    + timedelta(days=goal["interval_days"])
                ).isoformat()
                if released
                else ""
            )
        expected.append(row)
    if after["rows"] != expected:
        return "wrong_effect", 0.0
    return "verified", 1.0


VERIFIERS = {"calibration_receipt": calibration_receipt}
