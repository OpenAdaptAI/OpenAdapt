"""Collect READ step results from a run and point them at the run's Seal.

:func:`field_reads_from_report` lists the field reads a run's READ steps
produced. :func:`record_from_report` groups them into a
:class:`~openadapt_flow.records.schema.RecordRead` for one schema.
:func:`seal_field_reads` fills each requested Seal pointer from the run's
signed receipt (``receipt.json``): its sha256 and path.

Today the pointer is the existing run receipt, which covers the run, not
each value. When offline Seals with per-field commitments are available,
``SealRef.field_commitment`` carries the commitment for each value; until
then it stays unset, so a pointer never claims more than the receipt proves.
Only fields whose READ step asked for a Seal (``ReadProof.seal``) get one.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

from openadapt_flow.records.schema import FieldRead, RecordRead, RecordSchema, SealRef

__all__ = [
    "field_reads_from_report",
    "record_from_report",
    "rows_from_report",
    "seal_field_reads",
    "seal_record",
    "write_sealed_reads",
]


def field_reads_from_report(report: Any) -> list[FieldRead]:
    """Every field read in ``report`` (a RunReport), in step order."""

    return [r.field_read for r in report.results if r.field_read is not None]


def rows_from_report(report: Any) -> list[RecordRead]:
    """Every row the report's EXTRACT steps read, in step and page order."""

    return [
        row
        for r in getattr(report, "results", ())
        if r.extraction is not None
        for row in r.extraction.rows
    ]


def _seal_from_receipt(receipt_json: Path, prior: SealRef) -> SealRef:
    digest = hashlib.sha256(receipt_json.read_bytes()).hexdigest()
    return prior.model_copy(
        update={"receipt_sha256": digest, "receipt_path": str(receipt_json)}
    )


def seal_field_reads(
    reads: list[FieldRead], receipt_json: Path | str
) -> list[FieldRead]:
    """Fill the Seal pointer of every read that asked for one."""

    path = Path(receipt_json)
    out = []
    for read in reads:
        if read.seal is None:
            out.append(read)
        else:
            out.append(
                read.model_copy(update={"seal": _seal_from_receipt(path, read.seal)})
            )
    return out


def record_from_report(
    report: Any,
    schema: RecordSchema,
    *,
    run_id: Optional[str] = None,
) -> RecordRead:
    """The record ``report`` read for ``schema``; its key is the identity values."""

    by_field = {r.field: r for r in field_reads_from_report(report)}
    fields = tuple(by_field[s.name] for s in schema.fields if s.name in by_field)
    key = "|".join(
        str(by_field[n].value) if n in by_field else "" for n in schema.identity_fields
    )
    seal_run = next((f.seal.run_id for f in fields if f.seal is not None), None)
    record = RecordRead(
        schema_name=schema.name,
        schema_version=schema.version,
        record_key=key,
        run_id=run_id or seal_run or "unknown",
        read_at=getattr(report, "started_at", None)
        or datetime.now(timezone.utc).isoformat(),
        fields=fields,
    )
    record.check_against(schema)
    return record


def seal_record(record: RecordRead, receipt_json: Path | str) -> RecordRead:
    """``record`` with each requested Seal pointer filled from the receipt."""

    return record.model_copy(
        update={"fields": tuple(seal_field_reads(list(record.fields), receipt_json))}
    )


def write_sealed_reads(report: Any, receipt_json: Path | str) -> Optional[Path]:
    """Write ``records.json`` next to the receipt when the run read any fields.

    The rows of EXTRACT steps go to ``rows.json`` beside it, one
    :class:`RecordRead` each. Returns the first path written, or None when the
    run read nothing.
    """

    folder = Path(receipt_json).parent
    reads = seal_field_reads(field_reads_from_report(report), receipt_json)
    rows = [seal_record(row, receipt_json) for row in rows_from_report(report)]
    written = [
        _write_record_data(folder / name, items)
        for name, items in (("records.json", reads), ("rows.json", rows))
        if items
    ]
    return written[0] if written else None


def _write_record_data(out: Path, items: Sequence[FieldRead | RecordRead]) -> Path:
    import json

    from openadapt_flow import at_rest, sealed_set

    # The values read are record data: encrypted when written beside an
    # encrypted run (a "*" run file). Anywhere else they would be plaintext,
    # which only the recorded opt-out allows; strict and default modes refuse.
    if not sealed_set.is_sealed_path(out) and not at_rest.plaintext_allowed(
        f"the field values a run read ({out.name}) at {out}"
    ):
        raise at_rest.AtRestRefused(
            at_rest.refusal(
                f"the field values this run read at {out}",
                "that folder is not an encrypted run directory",
            )
            + " Or write the receipt into the encrypted run directory."
        )
    sealed_set.write_text(
        out, json.dumps([r.model_dump(mode="json") for r in items], indent=2) + "\n"
    )
    return out
