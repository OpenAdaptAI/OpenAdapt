"""Tests for backend-neutral ExtractResult -> SourceSnapshot adapter."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from openadapt.collection_disposition import (
    DispositionSession,
    reconcile_collections,
)
from openadapt.extract_snapshot_adapter import adapt_extract_result_to_snapshot

_CAPTURED_AT = "2026-07-01T12:00:00Z"


@dataclass
class _StubExtractResult:
    rows: list[dict[str, Any]]
    completeness: str
    hidden_rows: int = 0
    needs_review_count: int = 0


def test_counted_complete_snapshot_from_object_and_dict() -> None:
    obj = _StubExtractResult(
        rows=[
            {
                "sku": "Part-AbC-01",
                "name": "Alpha Valve",
                "qty": "10",
                "uom": "EA",
                "variant": "Brass",
                "warehouse": "West-2",
            },
            {
                "sku": "Part-XyZ-02",
                "name": "Beta Sensor",
                "qty": "4",
                "uom": "BOX",
            },
        ],
        completeness="counted",
        hidden_rows=0,
        needs_review_count=0,
    )
    snap_obj = adapt_extract_result_to_snapshot(
        obj,
        source_id="web_dom",
        source_label="Web Portal Table",
        captured_at_iso=_CAPTURED_AT,
        key_field="sku",
        label_field="name",
        quantity_field="qty",
        unit_field="uom",
        variant_field="variant",
    )
    assert snap_obj.is_complete is True
    assert snap_obj.missing_reason is None
    assert len(snap_obj.items) == 2
    # Exact case-sensitive identities preserved
    assert snap_obj.items[0].canonical_key == "Part-AbC-01"
    assert snap_obj.items[0].display_label == "Alpha Valve"
    assert snap_obj.items[0].quantity_or_strength == "10"
    assert snap_obj.items[0].unit == "EA"
    assert snap_obj.items[0].form_or_variant == "Brass"
    assert snap_obj.items[0].metadata == {"warehouse": "West-2"}

    # Equivalent dict input (e.g. from Windows UIA or Citrix JSON extractor)
    snap_dict = adapt_extract_result_to_snapshot(
        {
            "rows": obj.rows,
            "completeness": "counted",
            "hidden_rows": 0,
            "needs_review_count": 0,
        },
        source_id="uia_grid",
        source_label="Desktop ERP Grid",
        captured_at_iso=_CAPTURED_AT,
        key_field="sku",
        label_field="name",
        row_id_field="sku",
    )
    assert snap_dict.is_complete is True
    assert snap_dict.items[0].row_id == "Part-AbC-01"
    assert snap_dict.items[1].row_id == "Part-XyZ-02"


def test_paged_to_end_requires_explicit_opt_in() -> None:
    res = _StubExtractResult(
        rows=[{"id": "ITEM-1", "title": "Line 1"}],
        completeness="paged_to_end",
        hidden_rows=0,
        needs_review_count=0,
    )
    default_snap = adapt_extract_result_to_snapshot(
        res,
        source_id="src_a",
        source_label="Source A",
        captured_at_iso=_CAPTURED_AT,
        key_field="id",
        label_field="title",
    )
    assert default_snap.is_complete is False
    assert "paged_to_end_not_accepted" in (default_snap.missing_reason or "")

    accepted_snap = adapt_extract_result_to_snapshot(
        res,
        source_id="src_a",
        source_label="Source A",
        captured_at_iso=_CAPTURED_AT,
        key_field="id",
        label_field="title",
        accept_paged_to_end=True,
    )
    assert accepted_snap.is_complete is True
    assert accepted_snap.missing_reason is None


@pytest.mark.parametrize(
    (
        "completeness",
        "hidden_rows",
        "needs_review_count",
        "accept_paged",
        "expected_fragment",
    ),
    [
        ("visible_page", 0, 0, True, "completeness=visible_page"),
        ("counted", 2, 0, False, "hidden_rows=2"),
        ("counted", 0, 1, False, "needs_review_count=1"),
        ("paged_to_end", 1, 0, True, "hidden_rows=1"),
        ("paged_to_end", 0, 3, True, "needs_review_count=3"),
        ("partial_scroll", 0, 0, True, "completeness=unknown:partial_scroll"),
    ],
)
def test_incomplete_extract_results_fail_closed_and_block_disposition_finalization(
    completeness: str,
    hidden_rows: int,
    needs_review_count: int,
    accept_paged: bool,
    expected_fragment: str,
) -> None:
    snap = adapt_extract_result_to_snapshot(
        _StubExtractResult(
            rows=[{"id": "K-1", "title": "Widget"}],
            completeness=completeness,
            hidden_rows=hidden_rows,
            needs_review_count=needs_review_count,
        ),
        source_id="src_incomplete",
        source_label="Incomplete Source",
        captured_at_iso=_CAPTURED_AT,
        key_field="id",
        label_field="title",
        accept_paged_to_end=accept_paged,
    )
    assert snap.is_complete is False
    assert expected_fragment in (snap.missing_reason or "")

    diff = reconcile_collections("entity-42", [snap])
    assert diff.is_complete is False
    session = DispositionSession(diff)
    can_fin, reasons = session.can_finalize()
    assert can_fin is False
    assert any("incomplete_source:src_incomplete" in r for r in reasons)


def test_validation_rejects_negative_counts_and_missing_fields() -> None:
    with pytest.raises(ValueError, match="hidden_rows"):
        adapt_extract_result_to_snapshot(
            {"rows": [], "completeness": "counted", "hidden_rows": -1},
            source_id="s1",
            source_label="S1",
            captured_at_iso=_CAPTURED_AT,
            key_field="id",
            label_field="title",
        )

    with pytest.raises(ValueError, match="missing required key_field"):
        adapt_extract_result_to_snapshot(
            {"rows": [{"title": "No Key"}], "completeness": "counted"},
            source_id="s1",
            source_label="S1",
            captured_at_iso=_CAPTURED_AT,
            key_field="id",
            label_field="title",
        )
