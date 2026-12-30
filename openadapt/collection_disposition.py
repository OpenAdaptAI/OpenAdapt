"""Domain-agnostic N-source collection comparison and per-row disposition engine.

Provides the ``openadapt.collection-disposition/v1`` horizontal primitive for
reconciling structured collections across N heterogeneous sources (such as
inventory ledgers, vendor catalogs, purchase order line items, or directory
exports):

- Preserves every raw ``SourceRow`` without auto-merging or silently
  substituting differing values, units, variants, or schedules.
- Explicitly distinguishes ``MISSING_SOURCE`` (when a source snapshot is
  incomplete, e.g. truncated pagination, expired grant, or missing page) from
  ``ABSENT_IN_SOURCE`` (when a complete source does not contain an item).
- Detects duplicates within a single source (``DUPLICATE_IN_SOURCE``),
  ambiguous matches (``AMBIGUOUS_MATCH``), and value/unit/variant/timing
  discrepancies.
- Tracks explicit human dispositions per ``canonical_key`` / ``row_id`` with
  actor, timestamp, and rationale, blocking finalization if any source is
  incomplete or any row/discrepancy remains unadjudicated.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from openadapt.workstation_profile import parse_iso8601_utc

COLLECTION_DISPOSITION_SCHEMA = "openadapt.collection-disposition/v1"


class DiscrepancyKind(str, Enum):
    """Typed classification of cross-source and intra-source discrepancies."""

    MISSING_SOURCE = "missing_source"
    ABSENT_IN_SOURCE = "absent_in_source"
    VALUE_MISMATCH = "value_mismatch"
    UNIT_MISMATCH = "unit_mismatch"
    VARIANT_MISMATCH = "variant_mismatch"
    TIMING_MISMATCH = "timing_mismatch"
    DUPLICATE_IN_SOURCE = "duplicate_in_source"
    AMBIGUOUS_MATCH = "ambiguous_match"


class DispositionAction(str, Enum):
    """Explicit human adjudication actions for reconciled collection items."""

    KEEP = "keep"
    MODIFY = "modify"
    REMOVE = "remove"
    HOLD = "hold"
    DEFER = "defer"
    ESCALATE = "escalate"


class SourceRow(BaseModel):
    """Raw item row captured from a single source without lossy normalization."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    row_id: str
    source_id: str
    canonical_key: str
    display_label: str
    quantity_or_strength: str | None = None
    unit: str | None = None
    form_or_variant: str | None = None
    schedule_or_timing: str | None = None
    status: str = "active"
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("row_id", "source_id", "canonical_key", "display_label", "status")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped


class SourceSnapshot(BaseModel):
    """Point-in-time snapshot from one source, including completeness metadata."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str
    source_label: str
    captured_at_iso: str
    is_complete: bool
    missing_reason: str | None = None
    items: list[SourceRow] = Field(default_factory=list)

    @field_validator("source_id", "source_label")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped

    @field_validator("captured_at_iso")
    @classmethod
    def _validate_captured_at(cls, value: str) -> str:
        parse_iso8601_utc(value)
        return value

    @model_validator(mode="after")
    def _validate_rows(self) -> SourceSnapshot:
        seen_row_ids: set[str] = set()
        for row in self.items:
            if row.source_id != self.source_id:
                raise ValueError(
                    f"row {row.row_id!r} has source_id={row.source_id!r}, "
                    f"expected {self.source_id!r}"
                )
            if row.row_id in seen_row_ids:
                raise ValueError(
                    f"duplicate row_id {row.row_id!r} inside source {self.source_id!r}"
                )
            seen_row_ids.add(row.row_id)
        return self


class Discrepancy(BaseModel):
    """Structured discrepancy emitted during N-source reconciliation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: DiscrepancyKind
    canonical_key: str | None = None
    source_ids: list[str]
    row_ids: list[str] = Field(default_factory=list)
    detail: str


class ReconciledGroup(BaseModel):
    """All raw rows sharing a canonical_key alongside their detected discrepancies."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    canonical_key: str
    rows_by_source: dict[str, list[SourceRow]]
    all_rows: list[SourceRow]
    discrepancies: list[Discrepancy] = Field(default_factory=list)
    has_discrepancies: bool = False


class ReconciliationDiff(BaseModel):
    """Complete N-source reconciliation diff preserving raw rows and completeness."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = COLLECTION_DISPOSITION_SCHEMA
    entity_id: str
    source_ids: list[str]
    incomplete_sources: dict[str, str]
    is_complete: bool
    source_discrepancies: list[Discrepancy]
    groups: list[ReconciledGroup]
    all_discrepancies: list[Discrepancy]


class DispositionDecision(BaseModel):
    """Auditable human disposition recorded for a canonical_key or specific row_id."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    canonical_key: str
    row_id: str | None = None
    action: DispositionAction
    actor_id: str
    decided_at_iso: str
    rationale: str
    modified_fields: dict[str, Any] = Field(default_factory=dict)

    @field_validator("canonical_key", "actor_id", "rationale")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped

    @field_validator("decided_at_iso")
    @classmethod
    def _validate_decided_at(cls, value: str) -> str:
        parse_iso8601_utc(value)
        return value


class FinalizationCheck(BaseModel):
    """Detailed finalization readiness status for a DispositionSession."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    can_finalize: bool
    blocking_reasons: list[str]
    incomplete_source_ids: list[str]
    unadjudicated_keys: list[str]
    unadjudicated_row_ids: list[str]


def _normalize_optional(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip().casefold()
    return stripped if stripped else None


def _distinct_normalized(values: Sequence[str | None]) -> set[str | None]:
    return {_normalize_optional(v) for v in values}


def reconcile_collections(
    entity_id: str, snapshots: Sequence[SourceSnapshot]
) -> ReconciliationDiff:
    """Compare N ``SourceSnapshot`` instances for *entity_id* without lossy merging."""
    clean_entity_id = entity_id.strip()
    if not clean_entity_id:
        raise ValueError("entity_id must be non-empty")
    if not snapshots:
        raise ValueError("snapshots must contain at least one SourceSnapshot")

    source_ids: list[str] = []
    seen_sources: set[str] = set()
    incomplete_sources: dict[str, str] = {}
    complete_source_ids: list[str] = []
    source_discrepancies: list[Discrepancy] = []

    for snap in snapshots:
        if snap.source_id in seen_sources:
            raise ValueError(f"duplicate source_id {snap.source_id!r} in snapshots")
        seen_sources.add(snap.source_id)
        source_ids.append(snap.source_id)
        if not snap.is_complete:
            reason = (snap.missing_reason or "incomplete_source").strip()
            incomplete_sources[snap.source_id] = reason
            source_discrepancies.append(
                Discrepancy(
                    kind=DiscrepancyKind.MISSING_SOURCE,
                    canonical_key=None,
                    source_ids=[snap.source_id],
                    row_ids=[],
                    detail=(
                        f"Source {snap.source_id!r} ({snap.source_label}) is incomplete: "
                        f"{reason}"
                    ),
                )
            )
        else:
            complete_source_ids.append(snap.source_id)

    # Group raw rows by normalized canonical_key while preserving exact SourceRow objects.
    grouped_rows: dict[str, dict[str, list[SourceRow]]] = defaultdict(
        lambda: defaultdict(list)
    )
    canonical_display_key: dict[str, str] = {}
    for snap in snapshots:
        for row in snap.items:
            norm_key = row.canonical_key.strip().casefold()
            canonical_display_key.setdefault(norm_key, row.canonical_key)
            grouped_rows[norm_key][snap.source_id].append(row)

    groups: list[ReconciledGroup] = []
    all_discrepancies: list[Discrepancy] = list(source_discrepancies)

    for norm_key in sorted(grouped_rows):
        display_key = canonical_display_key[norm_key]
        rows_by_source: dict[str, list[SourceRow]] = {
            sid: list(grouped_rows[norm_key].get(sid, [])) for sid in source_ids
        }
        all_rows = [row for sid in source_ids for row in rows_by_source[sid]]
        all_row_ids = [row.row_id for row in all_rows]
        present_sources = [sid for sid in source_ids if rows_by_source[sid]]
        discrepancies: list[Discrepancy] = []

        # 1. Duplicate rows within a single source.
        for sid in source_ids:
            source_rows = rows_by_source[sid]
            if len(source_rows) > 1:
                discrepancies.append(
                    Discrepancy(
                        kind=DiscrepancyKind.DUPLICATE_IN_SOURCE,
                        canonical_key=display_key,
                        source_ids=[sid],
                        row_ids=[r.row_id for r in source_rows],
                        detail=(
                            f"Source {sid!r} contains {len(source_rows)} duplicate rows "
                            f"for canonical_key {display_key!r}."
                        ),
                    )
                )

        # 2. Confirmed absence in COMPLETE sources only (never conflated with MISSING_SOURCE).
        for sid in complete_source_ids:
            if not rows_by_source[sid]:
                discrepancies.append(
                    Discrepancy(
                        kind=DiscrepancyKind.ABSENT_IN_SOURCE,
                        canonical_key=display_key,
                        source_ids=[sid],
                        row_ids=[],
                        detail=(
                            f"Item {display_key!r} is absent from complete source {sid!r}."
                        ),
                    )
                )

        # 3. Cross-row attribute comparisons (never auto-merged or substituted).
        if len(all_rows) > 1:
            quantities = _distinct_normalized(
                [r.quantity_or_strength for r in all_rows]
            )
            if len(quantities) > 1:
                discrepancies.append(
                    Discrepancy(
                        kind=DiscrepancyKind.VALUE_MISMATCH,
                        canonical_key=display_key,
                        source_ids=present_sources,
                        row_ids=all_row_ids,
                        detail=(
                            f"Conflicting quantity_or_strength values for {display_key!r}: "
                            f"{sorted(str(v) for v in quantities)}"
                        ),
                    )
                )

            units = _distinct_normalized([r.unit for r in all_rows])
            if len(units) > 1:
                discrepancies.append(
                    Discrepancy(
                        kind=DiscrepancyKind.UNIT_MISMATCH,
                        canonical_key=display_key,
                        source_ids=present_sources,
                        row_ids=all_row_ids,
                        detail=(
                            f"Conflicting unit values for {display_key!r}: "
                            f"{sorted(str(v) for v in units)}"
                        ),
                    )
                )

            variants = _distinct_normalized([r.form_or_variant for r in all_rows])
            if len(variants) > 1:
                discrepancies.append(
                    Discrepancy(
                        kind=DiscrepancyKind.VARIANT_MISMATCH,
                        canonical_key=display_key,
                        source_ids=present_sources,
                        row_ids=all_row_ids,
                        detail=(
                            f"Conflicting form_or_variant values for {display_key!r}: "
                            f"{sorted(str(v) for v in variants)}"
                        ),
                    )
                )

            timings = _distinct_normalized([r.schedule_or_timing for r in all_rows])
            if len(timings) > 1:
                discrepancies.append(
                    Discrepancy(
                        kind=DiscrepancyKind.TIMING_MISMATCH,
                        canonical_key=display_key,
                        source_ids=present_sources,
                        row_ids=all_row_ids,
                        detail=(
                            f"Conflicting schedule_or_timing values for {display_key!r}: "
                            f"{sorted(str(v) for v in timings)}"
                        ),
                    )
                )

            labels = _distinct_normalized([r.display_label for r in all_rows])
            if len(labels) > 1:
                discrepancies.append(
                    Discrepancy(
                        kind=DiscrepancyKind.AMBIGUOUS_MATCH,
                        canonical_key=display_key,
                        source_ids=present_sources,
                        row_ids=all_row_ids,
                        detail=(
                            f"Ambiguous match for {display_key!r}: differing display_label "
                            f"values {sorted(str(v) for v in labels)}"
                        ),
                    )
                )

        all_discrepancies.extend(discrepancies)
        groups.append(
            ReconciledGroup(
                canonical_key=display_key,
                rows_by_source=rows_by_source,
                all_rows=all_rows,
                discrepancies=discrepancies,
                has_discrepancies=len(discrepancies) > 0,
            )
        )

    return ReconciliationDiff(
        entity_id=clean_entity_id,
        source_ids=source_ids,
        incomplete_sources=incomplete_sources,
        is_complete=len(incomplete_sources) == 0,
        source_discrepancies=source_discrepancies,
        groups=groups,
        all_discrepancies=all_discrepancies,
    )


class DispositionSession:
    """Tracks explicit human dispositions over a ``ReconciliationDiff``."""

    def __init__(self, diff: ReconciliationDiff) -> None:
        self._diff = diff
        self._groups_by_norm_key: dict[str, ReconciledGroup] = {
            g.canonical_key.strip().casefold(): g for g in diff.groups
        }
        self._group_decisions: dict[str, DispositionDecision] = {}
        self._row_decisions: dict[tuple[str, str], DispositionDecision] = {}

    @property
    def diff(self) -> ReconciliationDiff:
        return self._diff

    @property
    def decisions(self) -> list[DispositionDecision]:
        return list(self._group_decisions.values()) + list(self._row_decisions.values())

    def record_disposition(
        self,
        *,
        canonical_key: str,
        action: DispositionAction,
        actor_id: str,
        decided_at_iso: str,
        rationale: str,
        row_id: str | None = None,
        modified_fields: dict[str, Any] | None = None,
    ) -> DispositionDecision:
        """Record an explicit human disposition for a canonical_key or specific row_id."""
        norm_key = canonical_key.strip().casefold()
        group = self._groups_by_norm_key.get(norm_key)
        if group is None:
            raise KeyError(
                f"unknown canonical_key {canonical_key!r} in reconciliation diff"
            )

        clean_row_id: str | None = None
        if row_id is not None:
            clean_row_id = row_id.strip()
            valid_row_ids = {r.row_id for r in group.all_rows}
            if clean_row_id not in valid_row_ids:
                raise KeyError(
                    f"unknown row_id {clean_row_id!r} for canonical_key {group.canonical_key!r}"
                )

        decision = DispositionDecision(
            canonical_key=group.canonical_key,
            row_id=clean_row_id,
            action=action,
            actor_id=actor_id,
            decided_at_iso=decided_at_iso,
            rationale=rationale,
            modified_fields=dict(modified_fields or {}),
        )
        if clean_row_id is None:
            self._group_decisions[norm_key] = decision
        else:
            self._row_decisions[(norm_key, clean_row_id)] = decision
        return decision

    def check_finalization(self) -> FinalizationCheck:
        """Evaluate whether all sources are complete and all items are adjudicated."""
        blocking_reasons: list[str] = []
        incomplete_source_ids: list[str] = []
        unadjudicated_keys: list[str] = []
        unadjudicated_row_ids: list[str] = []

        for sid, reason in sorted(self._diff.incomplete_sources.items()):
            incomplete_source_ids.append(sid)
            blocking_reasons.append(f"incomplete_source:{sid}:{reason}")

        for group in self._diff.groups:
            norm_key = group.canonical_key.strip().casefold()
            has_group_decision = norm_key in self._group_decisions
            has_duplicates = any(
                d.kind == DiscrepancyKind.DUPLICATE_IN_SOURCE
                for d in group.discrepancies
            )

            if has_duplicates:
                # Duplicate rows inside a source must each be explicitly adjudicated
                # unless a group-level disposition is explicitly absent -> check per row.
                missing_rows = [
                    r.row_id
                    for r in group.all_rows
                    if (norm_key, r.row_id) not in self._row_decisions
                ]
                if missing_rows and not has_group_decision:
                    unadjudicated_keys.append(group.canonical_key)
                    unadjudicated_row_ids.extend(missing_rows)
                    blocking_reasons.append(
                        f"unadjudicated_duplicate_rows:{group.canonical_key}:{','.join(missing_rows)}"
                    )
                continue

            if has_group_decision:
                continue

            missing_rows = [
                r.row_id
                for r in group.all_rows
                if (norm_key, r.row_id) not in self._row_decisions
            ]
            if missing_rows:
                unadjudicated_keys.append(group.canonical_key)
                unadjudicated_row_ids.extend(missing_rows)
                blocking_reasons.append(
                    f"unadjudicated_item:{group.canonical_key}:rows={','.join(missing_rows)}"
                )

        return FinalizationCheck(
            can_finalize=len(blocking_reasons) == 0,
            blocking_reasons=blocking_reasons,
            incomplete_source_ids=incomplete_source_ids,
            unadjudicated_keys=unadjudicated_keys,
            unadjudicated_row_ids=unadjudicated_row_ids,
        )

    def can_finalize(self) -> tuple[bool, list[str]]:
        """Return ``(can_finalize, blocking_reasons)``."""
        result = self.check_finalization()
        return result.can_finalize, result.blocking_reasons
