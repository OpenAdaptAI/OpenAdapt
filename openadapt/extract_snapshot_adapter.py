"""Backend-neutral adapter from Flow ``ExtractResult`` to ``SourceSnapshot``.

Bridges any extractor returning the ``#3097`` ``ExtractResult`` contract
(Web DOM, Windows UIA, Citrix/native surface extractors, or dict payloads)
into ``openadapt.collection_disposition.SourceSnapshot`` for N-source
reconciliation and per-row human disposition.

Completeness fail-closed rules:
- ``completeness == "counted"`` with ``hidden_rows == 0`` and
  ``needs_review_count == 0`` -> ``is_complete=True``.
- ``completeness == "paged_to_end"`` -> ``is_complete=True`` ONLY when
  ``accept_paged_to_end=True`` AND ``hidden_rows == 0`` AND
  ``needs_review_count == 0``.
- ``completeness == "visible_page"``, any unknown completeness value, or any
  ``hidden_rows > 0`` / ``needs_review_count > 0`` -> ``is_complete=False``
  with an explicit, structured ``missing_reason``.
- Exact case-sensitive row identities (``canonical_key``, ``display_label``,
  ``row_id``) are preserved verbatim.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from openadapt.collection_disposition import SourceRow, SourceSnapshot

SUPPORTED_COMPLETENESS_VALUES: frozenset[str] = frozenset(
    {"counted", "paged_to_end", "visible_page"}
)


def _get_attr_or_key(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _coerce_non_negative_int(value: Any, field_name: str) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be a non-negative int, got {value!r}")
    if value < 0:
        raise ValueError(f"{field_name} must be >= 0, got {value}")
    return value


def _extract_row_mapping(row: Any, index: int) -> dict[str, Any]:
    if isinstance(row, Mapping):
        return dict(row)
    if hasattr(row, "model_dump"):
        dumped = row.model_dump(mode="python")
        if isinstance(dumped, Mapping):
            return dict(dumped)
    if hasattr(row, "__dict__"):
        return dict(vars(row))
    raise ValueError(
        f"extract_result.rows[{index}] must be a mapping or record object, "
        f"got {type(row).__name__}"
    )


def _optional_str(row_map: Mapping[str, Any], field: str | None) -> str | None:
    if not field or field not in row_map:
        return None
    raw = row_map[field]
    if raw is None:
        return None
    text = str(raw).strip()
    return text if text else None


def adapt_extract_result_to_snapshot(
    extract_result: Any,
    *,
    source_id: str,
    source_label: str,
    captured_at_iso: str,
    key_field: str,
    label_field: str,
    accept_paged_to_end: bool = False,
    row_id_field: str | None = None,
    quantity_field: str | None = None,
    unit_field: str | None = None,
    variant_field: str | None = None,
    timing_field: str | None = None,
    status_field: str | None = None,
) -> SourceSnapshot:
    """Adapt any ``ExtractResult``-shaped object or dict into a ``SourceSnapshot``.

    Preserves exact case-sensitive row identities and fails closed whenever
    pagination, hidden rows, or review flags prevent proving completeness.
    """
    if extract_result is None:
        raise ValueError("extract_result must not be None")
    if not isinstance(key_field, str) or not key_field.strip():
        raise ValueError("key_field must be a non-empty string")
    if not isinstance(label_field, str) or not label_field.strip():
        raise ValueError("label_field must be a non-empty string")

    raw_rows = _get_attr_or_key(extract_result, "rows", None)
    if (
        raw_rows is None
        or isinstance(raw_rows, (str, bytes))
        or not isinstance(raw_rows, Sequence)
    ):
        raise ValueError("extract_result.rows must be a sequence of row mappings")

    raw_completeness = _get_attr_or_key(extract_result, "completeness", None)
    completeness = str(
        getattr(raw_completeness, "value", raw_completeness) or ""
    ).strip()
    hidden_rows = _coerce_non_negative_int(
        _get_attr_or_key(extract_result, "hidden_rows", 0), "hidden_rows"
    )
    needs_review_count = _coerce_non_negative_int(
        _get_attr_or_key(extract_result, "needs_review_count", 0),
        "needs_review_count",
    )

    reasons: list[str] = []
    if completeness == "counted":
        pass
    elif completeness == "paged_to_end":
        if not accept_paged_to_end:
            reasons.append("completeness=paged_to_end_not_accepted")
    elif completeness == "visible_page":
        reasons.append("completeness=visible_page")
    else:
        reasons.append(f"completeness=unknown:{completeness or 'missing'}")

    if hidden_rows > 0:
        reasons.append(f"hidden_rows={hidden_rows}")
    if needs_review_count > 0:
        reasons.append(f"needs_review_count={needs_review_count}")

    is_complete = len(reasons) == 0
    missing_reason = None if is_complete else "; ".join(reasons)

    mapped_fields = {
        f
        for f in (
            key_field,
            label_field,
            row_id_field,
            quantity_field,
            unit_field,
            variant_field,
            timing_field,
            status_field,
        )
        if f
    }

    items: list[SourceRow] = []
    for idx, raw_row in enumerate(raw_rows):
        row_map = _extract_row_mapping(raw_row, idx)
        if key_field not in row_map or row_map[key_field] is None:
            raise ValueError(f"row {idx} is missing required key_field {key_field!r}")
        if label_field not in row_map or row_map[label_field] is None:
            raise ValueError(
                f"row {idx} is missing required label_field {label_field!r}"
            )

        canonical_key = str(row_map[key_field]).strip()
        display_label = str(row_map[label_field]).strip()
        if not canonical_key:
            raise ValueError(f"row {idx} has empty key_field {key_field!r}")
        if not display_label:
            raise ValueError(f"row {idx} has empty label_field {label_field!r}")

        if (
            row_id_field
            and row_id_field in row_map
            and row_map[row_id_field] is not None
        ):
            row_id = str(row_map[row_id_field]).strip()
            if not row_id:
                raise ValueError(f"row {idx} has empty row_id_field {row_id_field!r}")
        else:
            row_id = f"{source_id}:row:{idx}"

        status_val = _optional_str(row_map, status_field) or "active"
        metadata = {
            str(k): v for k, v in row_map.items() if str(k) not in mapped_fields
        }
        items.append(
            SourceRow(
                row_id=row_id,
                source_id=source_id,
                canonical_key=canonical_key,
                display_label=display_label,
                quantity_or_strength=_optional_str(row_map, quantity_field),
                unit=_optional_str(row_map, unit_field),
                form_or_variant=_optional_str(row_map, variant_field),
                schedule_or_timing=_optional_str(row_map, timing_field),
                status=status_val,
                metadata=metadata,
            )
        )

    return SourceSnapshot(
        source_id=source_id,
        source_label=source_label,
        captured_at_iso=captured_at_iso,
        is_complete=is_complete,
        missing_reason=missing_reason,
        items=items,
    )


__all__ = [
    "SUPPORTED_COMPLETENESS_VALUES",
    "adapt_extract_result_to_snapshot",
]
