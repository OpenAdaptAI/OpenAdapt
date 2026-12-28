"""A run's Seal, read back for the finale's Seal card.

The finale draws the first checked run's Seal from two small files the engine
wrote: ``receipt.json`` (an allow-listed summary: counts, outcomes and
digests, no typed value, URL or screenshot) and ``seal.json`` (the key and the
signature over that run's ``report.json``).

Putting a Seal online is ``openadapt seal publish`` (:mod:`openadapt.seal_publish`):
it uploads the run's signed public card, and only after the person says yes.
A reviewer copy (:func:`write_reviewer_copy`) is a signed summary written into
``RUN_DIR/reviewer-copy/`` for the person to hand on themselves; it is never
uploaded.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

RECEIPT_SCHEMA = "openadapt.run-receipt/v2"
SEAL_SCHEMA = "openadapt.local-seal/v1"
#: Where a run's reviewer copy goes, apart from its private evidence.
REVIEWER_DIR = "reviewer-copy"


@dataclass(frozen=True)
class SealCard:
    """What the finale's Seal card shows, read from one run's files."""

    outcome: str
    steps_ok: int
    steps_total: int
    effects_confirmed: int
    effects_required: int
    checks_confirmed: int
    checks_required: int
    model_calls: int
    key_id: str
    report_sha256: str
    receipt: Mapping[str, Any]
    seal: Mapping[str, Any]
    # A card is a display snapshot. Export must recheck the original files.
    run_dir: Optional[Path] = field(default=None, repr=False, compare=False)

    @property
    def short_digest(self) -> str:
        return self.report_sha256[:12]


def read_card(run_dir: Path) -> Optional[SealCard]:
    """The Seal card for ``run_dir``, or None when its files are missing or odd."""

    try:
        receipt = json.loads(_summary_path(run_dir).read_text(encoding="utf-8"))
        seal = json.loads((run_dir / "seal.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(receipt, dict) or not isinstance(seal, dict):
        return None
    if receipt.get("schema_version") != RECEIPT_SCHEMA:
        return None
    if seal.get("schema") != SEAL_SCHEMA:
        return None
    try:
        return SealCard(
            outcome=str(receipt["outcome"]),
            steps_ok=int(receipt["steps_ok"]),
            steps_total=int(receipt["steps_total"]),
            effects_confirmed=int(receipt["effects_confirmed"]),
            effects_required=int(receipt["effects_required"]),
            checks_confirmed=int(receipt.get("postconditions_confirmed", 0)),
            checks_required=int(receipt.get("postconditions_required", 0)),
            model_calls=int(receipt["model_calls"]),
            key_id=str(seal["key_id"]),
            report_sha256=str(seal["subject_sha256"]),
            receipt=receipt,
            seal=seal,
            run_dir=run_dir,
        )
    except (KeyError, TypeError, ValueError):
        return None


def write_reviewer_copy(
    run_dir: Path, *, out_dir: Optional[Path] = None, signer: Any = None
) -> Any:
    """Write the run's reviewer copy into ``RUN_DIR/reviewer-copy/``. No network.

    Reads the run's ``seal.json`` with its run summary or, for a run on the
    sample app, its signed ``receipt.json``. Signed with ``signer``, by
    default the key that signed the run: the demo key for the sample app
    (a run there is never signed with this computer's Seal key), else the
    Seal key. A reviewer checks it against the key they pin for the run.
    Returns the :class:`openadapt.reviewer_export.ReviewerExport`.
    """
    from openadapt.reviewer_export import export_reviewer_summary

    def seal_signer():
        from openadapt_flow import offline_seal

        return offline_seal.signer_for(offline_seal.seal_home())

    return export_reviewer_summary(
        run_dir,
        out_dir=out_dir or run_dir / REVIEWER_DIR,
        signing_key=signer,
        signer_factory=seal_signer,
    )


__all__ = [
    "REVIEWER_DIR",
    "SealCard",
    "read_card",
    "write_reviewer_copy",
]


def _summary_path(run_dir: Path) -> Path:
    """``run-summary.json``; runs from before Flow 3.5 kept it as ``receipt.json``."""
    current = run_dir / "run-summary.json"
    return current if current.is_file() else run_dir / "receipt.json"
