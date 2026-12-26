"""CapturedDayBundle contract: structured EHR day capture with explicit ``not_checked`` provenance.

Implements the clean handoff between OpenAdapt UI/EHR readers and clinical
reasoning engines (e.g., Chart Voice / Finish Today's Notes / Enhance A/P):
- Every clinical domain (note, labs, imaging, medications, problem_list,
  outside_notes) carries an explicit ``CaptureStatus`` (``captured``,
  ``not_checked``, or ``failed``).
- Anything unreadable or skipped is ALWAYS recorded as ``not_checked`` or
  ``failed`` — **never** misrepresented as "absent" or "reviewed by clinician".
- Every encounter requires explicit clinician confirmation before any item
  can be counted toward documentation or MDM credit.
"""

from __future__ import annotations

import enum
from dataclasses import asdict, dataclass, field
from typing import Any

__all__ = [
    "CaptureStatus",
    "CapturedDayBundle",
    "CapturedEncounter",
    "CapturedField",
]


class CaptureStatus(str, enum.Enum):
    CAPTURED = "captured"
    NOT_CHECKED = "not_checked"
    FAILED = "failed"


@dataclass(frozen=True)
class CapturedField:
    status: CaptureStatus = CaptureStatus.NOT_CHECKED
    content: str = ""
    clinician_confirmed_reviewed: bool = False
    error_reason: str = ""


@dataclass(frozen=True)
class CapturedEncounter:
    encounter_id: str
    patient_id: str
    patient_name: str
    dob: str
    visit_date: str
    note: CapturedField = field(default_factory=CapturedField)
    labs: CapturedField = field(default_factory=CapturedField)
    imaging: CapturedField = field(default_factory=CapturedField)
    medications: CapturedField = field(default_factory=CapturedField)
    problem_list: CapturedField = field(default_factory=CapturedField)
    outside_notes: CapturedField = field(default_factory=CapturedField)

    def unchecked_domains(self) -> list[str]:
        """Return every clinical domain that was not successfully captured."""
        domains = ("note", "labs", "imaging", "medications", "problem_list", "outside_notes")
        return [d for d in domains if getattr(self, d).status != CaptureStatus.CAPTURED]


@dataclass(frozen=True)
class CapturedDayBundle:
    service_date: str
    source_ehr: str
    encounters: list[CapturedEncounter] = field(default_factory=list)
    capture_receipt_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
