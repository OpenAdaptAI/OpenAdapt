"""Detect auto-selected detail echoes when the next step explicitly picks the row.

Master-detail apps often auto-select row 1 when a search or filter runs,
updating a detail header (for example, ``Patient: Neil Sorenson (1984-03-12)``)
before the user's next click selects the target row. If that header is baked
into the search step's postcondition, any replay with a decoy row sorted above
the target halts on the search step before the row-selection click ever runs.

Unlike single-frame OCR heuristics, looking ahead to the immediately following
click provides workflow-level selection proof: when step ``j`` is a reversible,
off-row action (such as clicking Search, typing a query, or pressing Enter) and
step ``j + 1`` explicitly clicks the grid row whose entity appears in an
off-row detail line of step ``j``'s after-frame, that detail line belongs to
the explicit row-selection step rather than the search step.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional, Sequence

from openadapt_flow.ir import ActionKind, Step
from openadapt_flow.risk import infer_step_risk
from openadapt_flow.runtime.identity import lines_near_point
from openadapt_flow.vision.ocr import OcrLine, normalize_text

# Match ISO dates, slash dates, or alphanumeric/hyphenated/apostrophe words.
_TOKEN_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|[^\W_]+(?:[-'][^\W_]+)*"
)
_MIN_TOKEN_LEN = 3
_SAME_ROW_FALLBACK_PX = 20
_SAME_FIELD_X_TOLERANCE_PX = 40


def _entity_tokens(text: str) -> set[str]:
    """Extract normalized identifying tokens (names, IDs, dates) from text."""
    return {
        tok for tok in _TOKEN_RE.findall(text.casefold()) if len(tok) >= _MIN_TOKEN_LEN
    }


def _leading_label_word(text: str) -> Optional[str]:
    """Return the first alphabetic label word before a colon, if present."""
    head, sep, _ = text.partition(":")
    if not sep:
        return None
    words = _TOKEN_RE.findall(head.casefold())
    return words[0] if words else None


def _replaced_same_label_line(
    cand: OcrLine,
    before_lines: Sequence[OcrLine],
    *,
    min_confidence: float,
) -> bool:
    """True when ``cand`` replaced a prior line with the same label at the same spot."""
    cand_label = _leading_label_word(cand.text)
    if cand_label is None:
        return False
    cx, cy, _, ch = cand.region
    cand_mid_y = cy + ch // 2
    cand_norm = normalize_text(cand.text)
    for prior in before_lines:
        if prior.confidence < min_confidence:
            continue
        if normalize_text(prior.text) == cand_norm:
            continue
        px, py, _, ph = prior.region
        prior_mid_y = py + ph // 2
        if (
            abs(px - cx) <= _SAME_FIELD_X_TOLERANCE_PX
            and abs(prior_mid_y - cand_mid_y) <= max(ch, ph)
            and _leading_label_word(prior.text) == cand_label
        ):
            return True
    return False


def _clicked_row_tokens(
    next_step: Step,
    row_lines: Sequence[OcrLine],
) -> set[str]:
    """Collect entity tokens identifying the row clicked by ``next_step``."""
    tokens: set[str] = set()
    for line in row_lines:
        tokens.update(_entity_tokens(line.text))
    anchor = next_step.anchor
    if anchor is not None:
        for text in (
            anchor.context_text,
            anchor.ocr_text,
            anchor.structured_identity,
        ):
            if text:
                tokens.update(_entity_tokens(text))
    return tokens


def auto_selected_detail_lines(
    step: Step,
    event: Mapping[str, Any],
    next_step: Optional[Step],
    before_lines: Sequence[OcrLine],
    after_lines: Sequence[OcrLine],
    *,
    min_confidence: float = 0.5,
) -> list[OcrLine]:
    """Return off-row detail lines in ``after_lines`` echoed from ``next_step``'s row.

    Returns an empty list unless all of the following hold:
    1. ``next_step`` is an explicit CLICK on the same surface with an anchor.
    2. ``step`` is a reversible CLICK, TYPE, or KEY with no recorded effects or
       system-of-record delta, and did not itself click ``next_step``'s row.
    3. A confident off-row line in ``after_lines`` restates at least two
       identifying tokens from ``next_step``'s clicked row (or one token when
       the row has only one token and the line replaced a same-label field at
       the same position in ``before_lines``).
    """
    if (
        next_step is None
        or next_step.action is not ActionKind.CLICK
        or next_step.anchor is None
        or next_step.surface != step.surface
    ):
        return []
    if step.action not in (ActionKind.CLICK, ActionKind.TYPE, ActionKind.KEY):
        return []
    if step.effects or event.get("effects") or event.get("sor_after") is not None:
        return []
    if infer_step_risk(step).risk == "irreversible":
        return []

    confident_after = [
        line for line in after_lines if line.confidence >= min_confidence
    ]
    next_y = next_step.anchor.click_point[1]
    next_row_lines: list[OcrLine] = lines_near_point(confident_after, next_y)

    if step.action is ActionKind.CLICK and step.anchor is not None:
        step_y = step.anchor.click_point[1]
        if (next_row_lines and lines_near_point(next_row_lines, step_y)) or abs(
            step_y - next_y
        ) <= _SAME_ROW_FALLBACK_PX:
            return []

    row_tokens = _clicked_row_tokens(next_step, next_row_lines)
    if not row_tokens:
        return []

    row_line_ids = {id(line) for line in next_row_lines}
    typed_norm = (
        normalize_text(step.text)
        if step.action is ActionKind.TYPE and step.text
        else None
    )

    echoes: list[OcrLine] = []
    for line in confident_after:
        if id(line) in row_line_ids or lines_near_point([line], next_y):
            continue
        if typed_norm is not None and normalize_text(line.text) == typed_norm:
            continue
        overlap = _entity_tokens(line.text) & row_tokens
        if len(overlap) >= 2:
            echoes.append(line)
        elif (
            len(overlap) == 1
            and len(row_tokens) == 1
            and _replaced_same_label_line(
                line, before_lines, min_confidence=min_confidence
            )
        ):
            echoes.append(line)
    return echoes
