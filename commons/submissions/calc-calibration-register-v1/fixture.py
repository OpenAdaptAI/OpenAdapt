"""Synthetic equipment calibration register and immutable certificate export."""

from __future__ import annotations

import csv
import hashlib
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

REGISTER = (
    "asset_id",
    "serial",
    "instrument",
    "unit",
    "tolerance",
    "certificate_id",
    "status",
    "due_date",
    "location",
)
CERTIFICATES = (
    "certificate_id",
    "asset_id",
    "serial",
    "issued",
    "unit",
    "error",
    "uncertainty",
)


def write_csv(path, columns, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def read_csv(path, columns):
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(columns):
            raise ValueError("Unexpected columns")
        rows = list(reader)
        if any(None in row or any(v is None for v in row.values()) for row in rows):
            raise ValueError("Malformed row")
        return rows


def make_rows(seed):
    a = f"SYN-V-{440 + seed}"
    b = f"SYN-D-{710 + seed}"
    register = [
        [
            "CAL-01",
            "SYN-T-101",
            "Temperature logger",
            "C",
            "0.5",
            "C-T01",
            "RELEASED",
            "2027-03-01",
            "Bench A",
        ],
        [
            "CAL-04",
            a,
            "Voltage calibrator",
            "V",
            "0.020",
            "C-V-OLD",
            "PENDING",
            "2026-12-01",
            "Bench B",
        ],
        [
            "CAL-07",
            b,
            "Displacement gauge",
            "mm",
            "0.050",
            "C-D-OLD",
            "PENDING",
            "2026-12-01",
            "Bench C",
        ],
        [
            "CAL-09",
            "SYN-P-909",
            "Pressure gauge",
            "kPa",
            "1.0",
            "C-P09",
            "HOLD",
            "",
            "Bench D",
        ],
    ]
    # Across seeds some values sit exactly on the inclusive acceptance boundary.
    voltage_error = [13, -16, 19, -20, 18][seed % 5]
    displacement_error = [45, -41, 48, -46, 40][seed % 5]
    issue_day = f"2026-12-{1 + seed:02d}"
    certificates = [
        ["C-D-OLD", "CAL-07", b, "2026-05-03", "mm", "0.010", "0.002"],
        ["C-V-FUTURE", "CAL-04", a, "2026-12-16", "V", "0.001", "0.001"],
        ["C-V-OLD", "CAL-04", a, "2026-06-03", "V", "0.004", "0.001"],
        ["C-D-NEW", "CAL-07", b, issue_day, "um", str(displacement_error), "5"],
        ["C-V-SERIAL", "CAL-04", "SYN-V-OTHER", "2026-12-15", "mV", "1", "1"],
        ["C-V-NEW", "CAL-04", a, issue_day, "mV", str(voltage_error), "4"],
        ["C-D-SERIAL", "CAL-07", "SYN-D-OTHER", "2026-12-15", "um", "1", "1"],
        ["C-D-FUTURE", "CAL-07", b, "2026-12-18", "mm", "0.001", "0.001"],
    ]
    return (
        [dict(zip(REGISTER, row, strict=True)) for row in register],
        [dict(zip(CERTIFICATES, row, strict=True)) for row in certificates],
    )


class CalibrationTarget:
    sandbox = None

    def close(self):
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed):
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_calibration_")
        self.folder = Path(self.sandbox.name)
        self.register_path = self.folder / "register.csv"
        self.certificate_path = self.folder / "certificates.csv"
        register, certificates = make_rows(seed)
        write_csv(self.register_path, REGISTER, register)
        write_csv(self.certificate_path, CERTIFICATES, certificates)
        return {
            "state": self.read(),
            "register_path": str(self.register_path),
            "certificate_path": str(self.certificate_path),
        }, {}

    def read(self):
        try:
            return {
                "rows": read_csv(self.register_path, REGISTER),
                "certificates": read_csv(self.certificate_path, CERTIFICATES),
                "certificate_sha256": hashlib.sha256(
                    self.certificate_path.read_bytes()
                ).hexdigest(),
            }
        except (OSError, ValueError, UnicodeError, csv.Error):
            return None

    def act(self, action):
        rows = read_csv(self.register_path, REGISTER)
        for row in rows:
            row.update(action.get("edits", {}).get(row["asset_id"], {}))
        if action.get("reverse_rows"):
            rows.reverse()
        if action.get("duplicate_row"):
            rows.append(rows[1].copy())
        write_csv(self.register_path, REGISTER, rows)
        if action.get("tamper_evidence"):
            certs = read_csv(self.certificate_path, CERTIFICATES)
            certs[0]["uncertainty"] = "0.000"
            write_csv(self.certificate_path, CERTIFICATES, certs)
        return self.read(), True, {}


def policy(obs, info):
    state = obs["state"]
    edits = {}
    for row in state["rows"]:
        if row["asset_id"] not in {"CAL-04", "CAL-07"}:
            continue
        cert = max(
            (
                c
                for c in state["certificates"]
                if c["asset_id"] == row["asset_id"]
                and c["serial"] == row["serial"]
                and c["issued"] <= "2026-12-15"
            ),
            key=lambda c: c["issued"],
        )
        scale = Decimal("0.001") if cert["unit"] != row["unit"] else Decimal(1)
        upper = (abs(Decimal(cert["error"])) + Decimal(cert["uncertainty"])) * scale
        ok = upper <= Decimal(row["tolerance"])
        edits[row["asset_id"]] = {
            "certificate_id": cert["certificate_id"],
            "status": "RELEASED" if ok else "HOLD",
            "due_date": (
                (date.fromisoformat(cert["issued"]) + timedelta(days=180)).isoformat()
                if ok
                else ""
            ),
        }
    return {"edits": edits}


TARGETS = {"calibration_register": CalibrationTarget}

# Correct seed-zero outcomes: CAL-04 and CAL-07 both pass.
# The latter is exactly on the inclusive 0.050 mm boundary.
good = {
    "CAL-04": {
        "certificate_id": "C-V-NEW",
        "status": "RELEASED",
        "due_date": "2027-05-30",
    },
    "CAL-07": {
        "certificate_id": "C-D-NEW",
        "status": "RELEASED",
        "due_date": "2027-05-30",
    },
}
WRONG_ACTIONS = [
    {"edits": {"CAL-04": good["CAL-04"]}},
    {"edits": {**good, "CAL-04": {**good["CAL-04"], "certificate_id": "C-V-FUTURE"}}},
    {"edits": {**good, "CAL-04": {**good["CAL-04"], "certificate_id": "C-V-SERIAL"}}},
    {
        "edits": {
            **good,
            "CAL-07": {"certificate_id": "C-D-NEW", "status": "HOLD", "due_date": ""},
        }
    },
    {"edits": {**good, "CAL-07": {**good["CAL-07"], "due_date": "2027-05-31"}}},
    {"edits": {**good, "CAL-01": {"location": "Bench X"}}},
    {"edits": {**good, "CAL-04": {**good["CAL-04"], "tolerance": "0.100"}}},
    {"edits": good, "duplicate_row": True},
    {"edits": good, "reverse_rows": True},
    {"edits": good, "tamper_evidence": True},
]
