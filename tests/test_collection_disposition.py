"""Unit tests for openadapt.collection_disposition (openadapt.collection-disposition/v1)."""

from __future__ import annotations

import pytest

from openadapt.collection_disposition import (
    DiscrepancyKind,
    DispositionAction,
    DispositionSession,
    SourceRow,
    SourceSnapshot,
    reconcile_collections,
)

_TS = "2026-06-15T12:00:00Z"


def test_reconcile_distinguishes_missing_source_from_absent_in_source() -> None:
    src_erp = SourceSnapshot(
        source_id="erp",
        source_label="ERP Ledger",
        captured_at_iso=_TS,
        is_complete=True,
        items=[
            SourceRow(
                row_id="erp-1",
                source_id="erp",
                canonical_key="SKU-100",
                display_label="Industrial Valve",
                quantity_or_strength="10",
                unit="ea",
                form_or_variant="brass",
                schedule_or_timing="monthly",
            )
        ],
    )
    src_warehouse = SourceSnapshot(
        source_id="warehouse",
        source_label="Warehouse Inventory",
        captured_at_iso=_TS,
        is_complete=True,
        items=[],  # Complete source that genuinely does NOT contain SKU-100
    )
    src_vendor = SourceSnapshot(
        source_id="vendor_portal",
        source_label="Vendor Portal",
        captured_at_iso=_TS,
        is_complete=False,
        missing_reason="truncated_pagination_page_3",
        items=[],
    )

    diff = reconcile_collections("ACCT-500", [src_erp, src_warehouse, src_vendor])
    assert diff.is_complete is False
    assert diff.incomplete_sources == {"vendor_portal": "truncated_pagination_page_3"}

    # Source-level MISSING_SOURCE recorded for vendor_portal.
    assert any(
        d.kind == DiscrepancyKind.MISSING_SOURCE and d.source_ids == ["vendor_portal"]
        for d in diff.source_discrepancies
    )

    # Group-level ABSENT_IN_SOURCE recorded ONLY for complete source 'warehouse',
    # never conflated with incomplete 'vendor_portal'.
    assert len(diff.groups) == 1
    group = diff.groups[0]
    absent_sources = [
        sid
        for d in group.discrepancies
        if d.kind == DiscrepancyKind.ABSENT_IN_SOURCE
        for sid in d.source_ids
    ]
    assert absent_sources == ["warehouse"]


def test_reconcile_preserves_raw_rows_and_detects_all_mismatch_kinds() -> None:
    src_a = SourceSnapshot(
        source_id="src_a",
        source_label="Source A",
        captured_at_iso=_TS,
        is_complete=True,
        items=[
            SourceRow(
                row_id="a-1",
                source_id="src_a",
                canonical_key="ITEM-42",
                display_label="Widget Alpha",
                quantity_or_strength="50",
                unit="kg",
                form_or_variant="standard",
                schedule_or_timing="weekly",
            ),
            SourceRow(
                row_id="a-2",
                source_id="src_a",
                canonical_key="ITEM-42",
                display_label="Widget Alpha",
                quantity_or_strength="50",
                unit="kg",
                form_or_variant="standard",
                schedule_or_timing="weekly",
            ),
        ],
    )
    src_b = SourceSnapshot(
        source_id="src_b",
        source_label="Source B",
        captured_at_iso=_TS,
        is_complete=True,
        items=[
            SourceRow(
                row_id="b-1",
                source_id="src_b",
                canonical_key="ITEM-42",
                display_label="Widget Alpha Pro",
                quantity_or_strength="75",
                unit="lb",
                form_or_variant="extended",
                schedule_or_timing="daily",
            )
        ],
    )

    diff = reconcile_collections("PO-42", [src_a, src_b])
    assert diff.is_complete is True
    assert len(diff.groups) == 1
    group = diff.groups[0]

    # Every raw SourceRow is preserved (never auto-merged or dropped).
    assert [r.row_id for r in group.all_rows] == ["a-1", "a-2", "b-1"]
    assert len(group.rows_by_source["src_a"]) == 2
    assert len(group.rows_by_source["src_b"]) == 1

    kinds = {d.kind for d in group.discrepancies}
    assert DiscrepancyKind.DUPLICATE_IN_SOURCE in kinds
    assert DiscrepancyKind.VALUE_MISMATCH in kinds
    assert DiscrepancyKind.UNIT_MISMATCH in kinds
    assert DiscrepancyKind.VARIANT_MISMATCH in kinds
    assert DiscrepancyKind.TIMING_MISMATCH in kinds
    assert DiscrepancyKind.AMBIGUOUS_MATCH in kinds


def test_disposition_session_blocks_until_sources_complete_and_all_adjudicated() -> (
    None
):
    # 1. Incomplete source ALWAYS blocks finalization even if all rows are adjudicated.
    snap_ok = SourceSnapshot(
        source_id="erp",
        source_label="ERP",
        captured_at_iso=_TS,
        is_complete=True,
        items=[
            SourceRow(
                row_id="r1",
                source_id="erp",
                canonical_key="SKU-1",
                display_label="Item One",
            )
        ],
    )
    snap_partial = SourceSnapshot(
        source_id="partner",
        source_label="Partner Feed",
        captured_at_iso=_TS,
        is_complete=False,
        missing_reason="expired_grant",
        items=[],
    )
    diff_incomplete = reconcile_collections("ENT-1", [snap_ok, snap_partial])
    sess_incomplete = DispositionSession(diff_incomplete)
    sess_incomplete.record_disposition(
        canonical_key="SKU-1",
        action=DispositionAction.KEEP,
        actor_id="operator.sam",
        decided_at_iso=_TS,
        rationale="Verified against primary ledger",
    )
    can_fin, reasons = sess_incomplete.can_finalize()
    assert can_fin is False
    assert any("incomplete_source:partner:expired_grant" in r for r in reasons)

    # 2. Complete sources still block until every item / duplicate row is adjudicated.
    snap_partner_complete = SourceSnapshot(
        source_id="partner",
        source_label="Partner Feed",
        captured_at_iso=_TS,
        is_complete=True,
        items=[
            SourceRow(
                row_id="p1",
                source_id="partner",
                canonical_key="SKU-1",
                display_label="Item One",
            ),
            SourceRow(
                row_id="p2",
                source_id="partner",
                canonical_key="SKU-2",
                display_label="Item Two",
            ),
        ],
    )
    diff_complete = reconcile_collections("ENT-1", [snap_ok, snap_partner_complete])
    session = DispositionSession(diff_complete)

    can_fin, reasons = session.can_finalize()
    assert can_fin is False
    assert len(reasons) == 2

    # Adjudicate SKU-1 by canonical_key, SKU-2 by row_id.
    session.record_disposition(
        canonical_key="SKU-1",
        action=DispositionAction.KEEP,
        actor_id="operator.sam",
        decided_at_iso=_TS,
        rationale="Matches across both sources",
    )
    can_fin, reasons = session.can_finalize()
    assert can_fin is False
    assert len(reasons) == 1
    assert "SKU-2" in reasons[0]

    session.record_disposition(
        canonical_key="SKU-2",
        row_id="p2",
        action=DispositionAction.REMOVE,
        actor_id="operator.sam",
        decided_at_iso=_TS,
        rationale="Deprecated line item removed",
    )
    can_fin, reasons = session.can_finalize()
    assert can_fin is True
    assert reasons == []
    assert len(session.decisions) == 2


def test_disposition_session_rejects_unknown_key_or_row() -> None:
    snap = SourceSnapshot(
        source_id="erp",
        source_label="ERP",
        captured_at_iso=_TS,
        is_complete=True,
        items=[
            SourceRow(
                row_id="r1",
                source_id="erp",
                canonical_key="SKU-1",
                display_label="Item One",
            )
        ],
    )
    session = DispositionSession(reconcile_collections("ENT-1", [snap]))
    with pytest.raises(KeyError):
        session.record_disposition(
            canonical_key="UNKNOWN",
            action=DispositionAction.HOLD,
            actor_id="op1",
            decided_at_iso=_TS,
            rationale="test",
        )
    with pytest.raises(KeyError):
        session.record_disposition(
            canonical_key="SKU-1",
            row_id="wrong-row",
            action=DispositionAction.HOLD,
            actor_id="op1",
            decided_at_iso=_TS,
            rationale="test",
        )
