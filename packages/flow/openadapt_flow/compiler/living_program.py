"""Living program compilation: 2-run coincidence pruning and guarded branch splicing.

Extends single-demonstration compiled workflows across subsequent runs without
LLM calls on the replay hot path:

1. **Automatic 2-run coincidence pruning** (``prune_coincidences_from_two_runs``):
   Compares a target's Run 1 scale-normalized OCR constellation against Run 2's
   OCR tokens around the aligned target region. Tokens that vanished or changed
   between Run 1 and Run 2 are pruned while invariant immediate field labels and
   static chrome tokens are preserved. Two runs cannot tell a static token from
   a coincidence when table rows shift, so value-shaped tokens (dates, times,
   IDs, counts) off the target's row and the per-row cells of look-alike rows
   are never kept as static, whatever Run 2 shows. When the target is a row
   action and its own row changed between runs, pruning is refused rather than
   leaving a position-only match. Pruning is a hit-rate aid, not PHI removal.
2. **Incremental PrepareCard branch splicing** (``splice_prepare_branch`` and
   ``match_branch``): Compiles a signed, zero-PHI operator ``PrepareResolution``
   for an unseen modal or choice dialog into a guarded conditional branch in a
   ``LivingBranchTable``. Subsequent runs auto-resolve that modal at $0 and 0
   human stops only when the portal origin matches, the exact option set
   matches, and the prompt matches the approved wording token for token, with
   variation allowed only inside the redacted slots (each a bounded span);
   novel or unsafe modals return ``None`` so execution halts safely to
   ``PrepareCard``.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Any, Mapping, Optional, Sequence

from pydantic import BaseModel, Field

from openadapt_flow.cloud_prepare_bridge import (
    ZeroPhiViolationError,
    assert_prepare_card_zero_phi,
    assert_zero_phi_value,
    prepare_resolution_to_human_input,
    verify_resolution_digest,
)
from openadapt_flow.copilot_protocol import HumanDecisionAction
from openadapt_flow.ir import Point, Region
from openadapt_flow.pixel_prepare_card import (
    OcrWord,
    _group_ocr_rows,
    _normalize_ocr_word,
    pixel_prepare_card_to_form_halt,
)
from openadapt_flow.report_redaction import REDACTED, find_unredacted
from openadapt_flow.runtime.constellation_grounder import (
    _IMMEDIATE_MAX_DX_ERR_NORM,
    _IMMEDIATE_MAX_DY_ERR_NORM,
    _ROW_BAND_DY_NORM,
    DEFAULT_MAX_ERR_NORM,
    DEFAULT_SIGMA_NORM,
    ConstellationToken,
    OcrToken,
    TargetConstellation,
    _group_tokens_by_row,
    _immediate_text_similarity,
    _is_dynamic_value_token,
    _is_table_row_dynamic_cell,
    _median_token_height,
    _point_in_region,
    _token_text_similarity,
    normalize_token_text,
)

#: Minimum Run 2 spatial-text match score for a Run 1 constellation token to survive.
DEFAULT_PRUNE_MIN_MATCH_SCORE = 0.35

#: Placeholder for a redacted slot in a stored prompt template.  OCR tokens are
#: normalized to alphanumeric edges, so no observed token can equal it.
SLOT_TOKEN = "<slot>"

#: Extra tokens a redacted slot may take beyond the span it covered when the
#: branch was spliced (a longer name, an added middle initial).
_SLOT_SPAN_SLACK = 2

#: Hard cap on the tokens any one redacted slot may consume.
_MAX_SLOT_TOKENS = 8

#: Minimum literal (non-slot) tokens in a redacted-slot template.
_MIN_TEMPLATE_LITERALS = 2

#: Safety-critical negation or hazard tokens that must never appear inside a
#: redacted slot.  This is a second check: every token outside the slots must
#: already match the approved wording exactly.
_HAZARD_CONTRADICTION_TOKENS = frozenset(
    {
        "abort",
        "alert",
        "blocked",
        "cancel",
        "cancelled",
        "canceled",
        "cannot",
        "conflict",
        "corrupt",
        "delete",
        "denied",
        "deny",
        "different",
        "duplicate",
        "error",
        "expired",
        "fail",
        "failed",
        "failure",
        "fraud",
        "inactive",
        "incorrect",
        "invalid",
        "locked",
        "mismatch",
        "missing",
        "never",
        "no",
        "not",
        "overwrite",
        "rejected",
        "revoked",
        "suspended",
        "terminated",
        "unable",
        "unauthorized",
        "unknown",
        "unverified",
        "void",
        "warning",
        "wrong",
    }
)


class PruningReport(BaseModel):
    """Structured report returned by :func:`prune_coincidences_from_two_runs`."""

    constellation: TargetConstellation
    kept_tokens: list[ConstellationToken]
    pruned_tokens: list[ConstellationToken]
    preserved_immediate_labels: list[str]
    run1_token_count: int
    run2_token_count: int
    kept_count: int
    pruned_count: int
    pruning_applied: bool = True
    skipped_reason: Optional[str] = None

    @property
    def cleaned_constellation(self) -> TargetConstellation:
        """Alias for ``constellation``."""
        return self.constellation


class GuardedBranch(BaseModel):
    """Deterministic zero-PHI conditional branch compiled from a PrepareResolution."""

    branch_id: str
    portal_origin: str
    control_label: str
    prompt_guard_tokens: tuple[str, ...]
    option_set: tuple[str, ...]
    allowed_options: tuple[str, ...]
    chosen_option: str
    allows_redacted_slots: bool = False
    #: Approved prompt wording, with :data:`SLOT_TOKEN` at each redacted slot.
    #: Empty for branches without redacted slots.
    prompt_template: tuple[str, ...] = ()
    #: Maximum observed tokens each slot of ``prompt_template`` may consume.
    slot_max_tokens: tuple[int, ...] = ()
    source_card_id: str
    resolution_digest_sha256: str
    operator_id: str
    remembered: bool = True

    def guard_key(
        self,
    ) -> tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...], bool]:
        """Return the canonical uniqueness key for this branch guard."""
        return (
            self.portal_origin.strip().casefold(),
            self.prompt_guard_tokens,
            self.prompt_template,
            self.option_set,
            self.allows_redacted_slots,
        )


class LivingBranchTable(BaseModel):
    """Collection of guarded modal/choice branches spliced across runs."""

    branches: list[GuardedBranch] = Field(default_factory=list)

    def __len__(self) -> int:
        return len(self.branches)

    def add(self, branch: GuardedBranch) -> None:
        """Insert or update a branch keyed by its exact guard signature."""
        key = branch.guard_key()
        for idx, existing in enumerate(self.branches):
            if existing.guard_key() == key:
                self.branches[idx] = branch
                return
        self.branches.append(branch)

    def match(
        self,
        *,
        modal_ocr_words: Sequence[OcrWord],
        observed_options: Sequence[str],
        portal_origin: Optional[str] = None,
    ) -> Optional[GuardedBranch]:
        """Match a live modal against stored guarded branches.

        ``portal_origin`` is required for a match; ``None`` always halts.
        """
        return match_branch(
            self,
            modal_ocr_words=modal_ocr_words,
            observed_options=observed_options,
            portal_origin=portal_origin,
        )


def _ocr_words_to_tokens(words: Sequence[OcrWord]) -> list[OcrToken]:
    """Convert ``OcrWord`` entries into word-level ``OcrToken`` instances."""
    tokens: list[OcrToken] = []
    for raw_item in words:
        word = _normalize_ocr_word(raw_item)
        if word is None:
            continue
        raw_text = word.text
        x = float(word.x)
        y = float(word.y)
        w = (
            float(word.width)
            if word.width > 0
            else max(1.0, float(len(raw_text)) * 8.0)
        )
        h = float(word.height) if word.height > 0 else 16.0
        conf = float(word.confidence)
        line_len = len(raw_text)
        for match in re.finditer(r"\S+", raw_text):
            piece = match.group(0)
            parts = re.split(r"(?<=[a-z])(?=[A-Z])", piece)
            cursor = match.start()
            sub_spans: list[tuple[int, int, str]] = []
            for part in parts:
                end = cursor + len(part)
                sub_spans.append((cursor, end, part))
                cursor = end
            for s_idx, e_idx, sub_word in sub_spans:
                norm = normalize_token_text(sub_word)
                if not norm:
                    continue
                start_frac = s_idx / line_len
                end_frac = e_idx / line_len
                wx0 = x + w * start_frac
                wx1 = x + w * end_frac
                ww = max(1.0, wx1 - wx0)
                tokens.append(
                    OcrToken(
                        text=sub_word,
                        norm_text=norm,
                        cx=(wx0 + wx1) / 2.0,
                        cy=y + h / 2.0,
                        w=ww,
                        h=h,
                        confidence=conf,
                    )
                )
    return tokens


def _score_constellation_token_against_run2(
    ct: ConstellationToken,
    tx2: float,
    ty2: float,
    run2_outside: Sequence[OcrToken],
    run2_med_h: float,
    *,
    sigma_norm: float,
    max_err_norm: float,
) -> float:
    """Return the best spatial-text match score in [0, 1] for ``ct`` on Run 2."""
    ex = tx2 + ct.dx_norm * run2_med_h
    ey = ty2 + ct.dy_norm * run2_med_h
    best_score = 0.0

    if ct.is_immediate_label:
        max_dx_err = _IMMEDIATE_MAX_DX_ERR_NORM + 0.15 * abs(ct.dx_norm)
        max_dy_err = _IMMEDIATE_MAX_DY_ERR_NORM + 0.08 * abs(ct.dy_norm)
        eff_sigma_x = sigma_norm * (1.0 + 0.08 * abs(ct.dx_norm))
        eff_sigma_y = min(sigma_norm, 1.1) * (1.0 + 0.05 * abs(ct.dy_norm))
        for lt in run2_outside:
            text_sim = _immediate_text_similarity(ct.norm_text, lt.norm_text)
            if text_sim <= 0.0:
                continue
            dx_err = abs(lt.cx - ex) / run2_med_h
            dy_err = abs(lt.cy - ey) / run2_med_h
            if dx_err > max_dx_err or dy_err > max_dy_err:
                continue
            spatial = math.exp(
                -0.5 * ((dx_err / eff_sigma_x) ** 2 + (dy_err / eff_sigma_y) ** 2)
            )
            combined = text_sim * spatial
            if combined > best_score:
                best_score = combined
        return best_score

    dist_norm = math.hypot(ct.dx_norm, ct.dy_norm)
    eff_sigma = sigma_norm * (1.0 + 0.08 * dist_norm)
    eff_max_err = max_err_norm * (1.0 + 0.08 * dist_norm)
    for lt in run2_outside:
        text_sim = _token_text_similarity(ct.norm_text, lt.norm_text)
        if text_sim <= 0.0:
            continue
        err_norm = math.hypot(lt.cx - ex, lt.cy - ey) / run2_med_h
        if err_norm > eff_max_err:
            continue
        spatial = math.exp(-0.5 * (err_norm / eff_sigma) ** 2)
        combined = text_sim * spatial
        if combined > best_score:
            best_score = combined
    return best_score


def _is_dynamic_cell(norm_text: str) -> bool:
    return _is_dynamic_value_token(norm_text) or _is_table_row_dynamic_cell(norm_text)


def _is_name_like_cell(text: str, norm_text: str) -> bool:
    """Return True for a capitalized alphabetic word typical of an entity name."""
    raw = text.strip()
    if len(norm_text) < 2 or not raw or raw.endswith(":"):
        return False
    if not raw[0].isupper():
        return False
    return norm_text.replace("-", "").replace("'", "").isalpha()


def _is_own_row_identity_cell(ct: ConstellationToken) -> bool:
    """Return True for a value-shaped or name-like cell on the target row."""
    return _is_dynamic_cell(ct.norm_text) or _is_name_like_cell(ct.text, ct.norm_text)


def _tokens_col_aligned(a: OcrToken, b: OcrToken, tol: float) -> bool:
    return (
        abs(a.cx - b.cx) <= tol or abs((a.cx - a.w / 2.0) - (b.cx - b.w / 2.0)) <= tol
    )


def _row_matches_target_structure(
    own_row_tokens: Sequence[OcrToken],
    candidate_tokens: Sequence[OcrToken],
    align_tol: float,
) -> bool:
    """Return True when ``candidate_tokens`` is a sibling table row."""
    if not own_row_tokens or not candidate_tokens:
        return False
    if any(tok.text.strip().endswith(":") for tok in candidate_tokens):
        return False
    for a in own_row_tokens:
        if not _is_dynamic_cell(a.norm_text):
            continue
        for b in candidate_tokens:
            if _is_dynamic_cell(b.norm_text) and _tokens_col_aligned(a, b, align_tol):
                return True
    for a in own_row_tokens:
        for b in candidate_tokens:
            if a.norm_text != b.norm_text or not _tokens_col_aligned(a, b, align_tol):
                continue
            for a2 in own_row_tokens:
                if abs(a2.cx - a.cx) <= align_tol:
                    continue
                if any(
                    _tokens_col_aligned(a2, b2, align_tol) for b2 in candidate_tokens
                ):
                    return True
    return False


def _constellation_row_matches_target_structure(
    own_row_tokens: Sequence[ConstellationToken],
    candidate_tokens: Sequence[ConstellationToken],
    align_tol_norm: float = 1.5,
) -> bool:
    """Return True when a Run 1 constellation row is a sibling table row."""
    if not own_row_tokens or not candidate_tokens:
        return False
    if any(tok.text.strip().endswith(":") for tok in candidate_tokens):
        return False
    for a in own_row_tokens:
        if not _is_dynamic_cell(a.norm_text):
            continue
        for b in candidate_tokens:
            if (
                _is_dynamic_cell(b.norm_text)
                and abs(a.dx_norm - b.dx_norm) <= align_tol_norm
            ):
                return True
    for a in own_row_tokens:
        for b in candidate_tokens:
            if (
                a.norm_text != b.norm_text
                or abs(a.dx_norm - b.dx_norm) > align_tol_norm
            ):
                continue
            for a2 in own_row_tokens:
                if abs(a2.dx_norm - a.dx_norm) <= align_tol_norm:
                    continue
                if any(
                    abs(a2.dx_norm - b2.dx_norm) <= align_tol_norm
                    for b2 in candidate_tokens
                ):
                    return True
    return False


def _run2_look_alike_rows(
    label_norms: set[str],
    run2_tokens: Sequence[OcrToken],
    run2_med_h: float,
    tx2: float,
    ty2: float,
    target_region_run2: Region,
    *,
    row_band_mode: bool = False,
) -> list[set[str]]:
    """Return token-text sets of Run 2 rows holding another copy of the target.

    A look-alike row is a row other than the target's that either contains
    every ``label`` token (one in the target's column) or, in row-band mode,
    shares the target row's repeating table column structure.
    """
    band_px = _ROW_BAND_DY_NORM * run2_med_h
    col_tol = target_region_run2[2] / 2.0 + run2_med_h
    align_tol = 1.5 * run2_med_h
    run2_own_row = (
        [
            tok
            for tok in run2_tokens
            if abs(tok.cy - ty2) <= band_px
            and not _point_in_region(tok.cx, tok.cy, target_region_run2)
        ]
        if row_band_mode
        else []
    )
    if not label_norms and not run2_own_row:
        return []
    rows: list[set[str]] = []
    for row_cy, members in _group_tokens_by_row(run2_tokens, run2_med_h):
        if abs(row_cy - ty2) <= band_px:
            continue
        norms = {run2_tokens[m].norm_text for m in members}
        if (
            label_norms
            and label_norms.issubset(norms)
            and any(
                run2_tokens[m].norm_text in label_norms
                and abs(run2_tokens[m].cx - tx2) <= col_tol
                for m in members
            )
        ):
            rows.append(norms)
            continue
        if row_band_mode and _row_matches_target_structure(
            run2_own_row, [run2_tokens[m] for m in members], align_tol
        ):
            rows.append(norms)
    return rows


def _classify_row_instance_tokens(
    constellation: TargetConstellation,
    run2_look_alike_rows: Sequence[set[str]] = (),
) -> tuple[set[int], set[int], set[str], bool]:
    """Split constellation tokens into instance data and own-row identity.

    Returns ``(instance_ids, own_row_identity, row_constant_norms, has_repeated_rows)``:
    indices that are never static (value-shaped tokens off the target row and
    non-constant cells of look-alike rows), indices of the target row's own
    distinguishing cells, constant column tokens shared across repeated rows,
    and whether repeated sibling rows were detected in either run.
    """
    tokens = constellation.tokens
    instance_ids: set[int] = set()

    def _own_row(ct: ConstellationToken) -> bool:
        return abs(ct.dy_norm) <= _ROW_BAND_DY_NORM

    for idx, ct in enumerate(tokens):
        if _own_row(ct):
            continue
        if _is_dynamic_cell(ct.norm_text):
            instance_ids.add(idx)

    # Group off-target-row tokens into rows by vertical offset.
    rows: list[tuple[float, list[int]]] = []
    for idx in sorted(range(len(tokens)), key=lambda i: tokens[i].dy_norm):
        ct = tokens[idx]
        if _own_row(ct):
            continue
        for r_idx, (row_dy, members) in enumerate(rows):
            if abs(ct.dy_norm - row_dy) <= _ROW_BAND_DY_NORM:
                members.append(idx)
                rows[r_idx] = (
                    sum(tokens[m].dy_norm for m in members) / len(members),
                    members,
                )
                break
        else:
            rows.append((ct.dy_norm, [idx]))

    label_norms = set(_tokenize_structural_words(constellation.label or ""))
    own_row_ids = {idx for idx, ct in enumerate(tokens) if _own_row(ct)}
    own_row_tokens = [tokens[i] for i in own_row_ids]
    look_alike_rows: list[list[int]] = []
    for _row_dy, members in rows:
        if label_norms and label_norms.issubset({tokens[m].norm_text for m in members}):
            look_alike_rows.append(members)
        elif (
            constellation.row_band_mode
            and _constellation_row_matches_target_structure(
                own_row_tokens, [tokens[m] for m in members]
            )
        ):
            look_alike_rows.append(members)

    if look_alike_rows or run2_look_alike_rows:
        # Cells present in every look-alike row and in the target's own row
        # (whose copy of the label sits inside the target region) are column
        # chrome such as a status or the button text itself.  Capture may have
        # dropped the sibling rows, so Run 2's look-alike rows count too.
        constant = {tokens[i].norm_text for i in own_row_ids} | label_norms
        for members in look_alike_rows:
            constant &= {tokens[m].norm_text for m in members}
        for norms in run2_look_alike_rows:
            constant &= norms
        for members in look_alike_rows:
            for m in members:
                if tokens[m].norm_text not in constant:
                    instance_ids.add(m)
        return (
            instance_ids,
            {i for i in own_row_ids if tokens[i].norm_text not in constant},
            constant,
            True,
        )
    # A row-band target without its own field label on the row is located by
    # its row's cells (capture may already have dropped the sibling rows).
    # Even when an adjacent column (such as Status="Active") was flagged as an
    # immediate label, value-shaped or name-like cells to the left on the
    # target's own row still identify which row to click.
    if constellation.row_band_mode:
        if not any(tokens[i].is_immediate_label for i in own_row_ids):
            return instance_ids, set(own_row_ids), set(), False
        left_identity = {
            i
            for i in own_row_ids
            if tokens[i].dx_norm < 0
            and not tokens[i].is_immediate_label
            and _is_own_row_identity_cell(tokens[i])
        }
        if left_identity:
            return instance_ids, left_identity, set(), False
    return instance_ids, set(), set(), False


def prune_coincidences_from_two_runs(
    constellation: TargetConstellation,
    run2_words: Sequence[OcrWord],
    *,
    target_region_run2: Region,
    target_point_run2: Optional[Point] = None,
    sigma_norm: float = DEFAULT_SIGMA_NORM,
    max_err_norm: float = DEFAULT_MAX_ERR_NORM,
    min_token_match_score: float = DEFAULT_PRUNE_MIN_MATCH_SCORE,
    min_surviving_tokens: int = 1,
) -> PruningReport:
    """Prune dynamic instance tokens by diffing Run 1's constellation against Run 2.

    Tokens present in Run 1 that vanished, moved away, or changed text in Run 2
    are removed from the static constellation. Invariant immediate field labels
    and static UI tokens are preserved.

    Two runs cannot separate a static token from a coincidence when rows shift
    (another record's row can land at the recorded offset), so two classes are
    pruned whatever Run 2 shows: value-shaped tokens (dates, times, IDs,
    counts) off the target's row, and cells of look-alike rows (rows holding
    another copy of the target ``label``) that are not constant across all of
    those rows. When the target sits in such a row (or is a row-band target
    with no field label on its own row), its own row's cells are its identity:
    they must match Run 2's target row, otherwise the constellation is
    returned unchanged with ``skipped_reason="row_identity_changed"``.

    If Run 2 produces too few surviving tokens (for example, due to empty OCR
    or misaligned screens), the original constellation is returned unchanged
    with ``pruning_applied=False``.
    """
    if min_surviving_tokens < 1:
        raise ValueError("min_surviving_tokens must be at least 1.")
    if not (0.0 < min_token_match_score <= 1.0):
        raise ValueError("min_token_match_score must lie in (0, 1].")

    run1_tokens = list(constellation.tokens)
    run2_tokens = _ocr_words_to_tokens(run2_words)

    if not run1_tokens:
        return PruningReport(
            constellation=constellation,
            kept_tokens=[],
            pruned_tokens=[],
            preserved_immediate_labels=[],
            run1_token_count=0,
            run2_token_count=len(run2_tokens),
            kept_count=0,
            pruned_count=0,
            pruning_applied=False,
            skipped_reason="empty_constellation",
        )

    if not run2_tokens:
        return PruningReport(
            constellation=constellation,
            kept_tokens=run1_tokens,
            pruned_tokens=[],
            preserved_immediate_labels=[
                ct.text for ct in run1_tokens if ct.is_immediate_label
            ],
            run1_token_count=len(run1_tokens),
            run2_token_count=0,
            kept_count=len(run1_tokens),
            pruned_count=0,
            pruning_applied=False,
            skipped_reason="empty_run2_ocr",
        )

    run2_med_h = _median_token_height(run2_tokens)
    tx2, ty2 = (
        (float(target_point_run2[0]), float(target_point_run2[1]))
        if target_point_run2 is not None
        else (
            target_region_run2[0] + target_region_run2[2] / 2.0,
            target_region_run2[1] + target_region_run2[3] / 2.0,
        )
    )
    run2_outside = [
        lt
        for lt in run2_tokens
        if not _point_in_region(lt.cx, lt.cy, target_region_run2)
    ]
    if not run2_outside:
        return PruningReport(
            constellation=constellation,
            kept_tokens=run1_tokens,
            pruned_tokens=[],
            preserved_immediate_labels=[
                ct.text for ct in run1_tokens if ct.is_immediate_label
            ],
            run1_token_count=len(run1_tokens),
            run2_token_count=len(run2_tokens),
            kept_count=len(run1_tokens),
            pruned_count=0,
            pruning_applied=False,
            skipped_reason="no_surrounding_run2_tokens",
        )

    def _unchanged(reason: str) -> PruningReport:
        return PruningReport(
            constellation=constellation,
            kept_tokens=run1_tokens,
            pruned_tokens=[],
            preserved_immediate_labels=[
                ct.text for ct in run1_tokens if ct.is_immediate_label
            ],
            run1_token_count=len(run1_tokens),
            run2_token_count=len(run2_tokens),
            kept_count=len(run1_tokens),
            pruned_count=0,
            pruning_applied=False,
            skipped_reason=reason,
        )

    (
        instance_ids,
        own_row_identity,
        row_constant_norms,
        has_repeated_rows,
    ) = _classify_row_instance_tokens(
        constellation,
        _run2_look_alike_rows(
            set(_tokenize_structural_words(constellation.label or "")),
            run2_tokens,
            run2_med_h,
            tx2,
            ty2,
            target_region_run2,
            row_band_mode=constellation.row_band_mode,
        ),
    )

    # A row-action target is told apart from its look-alike rows by its own
    # row's cells.  If those changed between runs (a different record), the
    # runs disagree on which row the step means; pruning them would leave a
    # position-only match, so refuse.  Run 2 evidence for own-row cells must
    # come from Run 2's target row, not a row above or below it.
    if own_row_identity:
        band_px = _ROW_BAND_DY_NORM * run2_med_h
        run2_own_row = [lt for lt in run2_outside if abs(lt.cy - ty2) <= band_px]
        for idx in own_row_identity:
            score = _score_constellation_token_against_run2(
                run1_tokens[idx],
                tx2,
                ty2,
                run2_own_row,
                run2_med_h,
                sigma_norm=sigma_norm,
                max_err_norm=max_err_norm,
            )
            if score < min_token_match_score:
                return _unchanged("row_identity_changed")

    kept: list[ConstellationToken] = []
    pruned: list[ConstellationToken] = []
    preserved_immediate: list[str] = []

    for idx, ct in enumerate(run1_tokens):
        if idx in instance_ids:
            # Dates, IDs and per-row cells are never static, even when a
            # shifted Run 2 row puts a look-alike value at the same offset.
            pruned.append(ct)
            continue
        if idx in own_row_identity:
            kept.append(ct)
            continue
        score = _score_constellation_token_against_run2(
            ct,
            tx2,
            ty2,
            run2_outside,
            run2_med_h,
            sigma_norm=sigma_norm,
            max_err_norm=max_err_norm,
        )
        if score >= min_token_match_score:
            kept.append(ct)
            if ct.is_immediate_label:
                preserved_immediate.append(ct.text)
        else:
            pruned.append(ct)

    if len(kept) < min_surviving_tokens:
        return _unchanged("insufficient_surviving_tokens")

    if has_repeated_rows or (
        constellation.row_band_mode
        and any(abs(ct.dy_norm) <= _ROW_BAND_DY_NORM for ct in run1_tokens)
    ):
        surviving_own_row = [
            ct
            for ct in kept
            if abs(ct.dy_norm) <= _ROW_BAND_DY_NORM
            and ct.norm_text not in row_constant_norms
        ]
        if not surviving_own_row:
            return _unchanged("no_row_identity_surviving")

    cleaned = constellation.model_copy(update={"tokens": kept})
    return PruningReport(
        constellation=cleaned,
        kept_tokens=kept,
        pruned_tokens=pruned,
        preserved_immediate_labels=preserved_immediate,
        run1_token_count=len(run1_tokens),
        run2_token_count=len(run2_tokens),
        kept_count=len(kept),
        pruned_count=len(pruned),
        pruning_applied=True,
        skipped_reason=None,
    )


def _normalize_option(text: str) -> str:
    return " ".join(text.split()).casefold()


_SLOT_MARKER = "\x00"


def _tokenize_prompt_template(text: str) -> tuple[str, ...]:
    """Tokenize a card reason, keeping each redacted run as one slot token."""
    marked = re.sub(re.escape(REDACTED), f" {_SLOT_MARKER} ", text, flags=re.IGNORECASE)
    tokens: list[str] = []
    for match in re.finditer(r"\S+", marked):
        piece = match.group(0)
        if piece == _SLOT_MARKER:
            if not tokens or tokens[-1] != SLOT_TOKEN:
                tokens.append(SLOT_TOKEN)
            continue
        for part in re.split(r"(?<=[a-z])(?=[A-Z])", piece):
            norm = normalize_token_text(part)
            if norm:
                tokens.append(norm)
    return tuple(tokens)


def _align_prompt_template(
    template: Sequence[str],
    observed: Sequence[str],
    slot_max_tokens: Sequence[int],
) -> Optional[list[int]]:
    """Align ``observed`` to ``template``; return each slot's consumed span.

    Every literal template token must equal the observed token at its
    position, with nothing before, after or between them except inside a
    slot. Each slot consumes between 1 and its bound of observed tokens, none
    of which may be a hazard token. Returns ``None`` when no alignment exists.
    """
    n_slots = sum(1 for tok in template if tok == SLOT_TOKEN)
    if len(slot_max_tokens) != n_slots:
        return None

    def _walk(t_idx: int, o_idx: int, slot_idx: int) -> Optional[list[int]]:
        if t_idx == len(template):
            return [] if o_idx == len(observed) else None
        tok = template[t_idx]
        if tok != SLOT_TOKEN:
            if o_idx < len(observed) and observed[o_idx] == tok:
                return _walk(t_idx + 1, o_idx + 1, slot_idx)
            return None
        bound = slot_max_tokens[slot_idx]
        for span in range(1, bound + 1):
            end = o_idx + span
            if end > len(observed):
                break
            if observed[end - 1] in _HAZARD_CONTRADICTION_TOKENS:
                break
            rest = _walk(t_idx + 1, end, slot_idx + 1)
            if rest is not None:
                return [span, *rest]
        return None

    return _walk(0, 0, 0)


def _tokenize_structural_words(text: str) -> tuple[str, ...]:
    """Split text into normalized word tokens, stripping redacted markers."""
    without_redacted = re.sub(re.escape(REDACTED), " ", text, flags=re.IGNORECASE)
    tokens: list[str] = []
    for match in re.finditer(r"\S+", without_redacted):
        piece = match.group(0)
        for part in re.split(r"(?<=[a-z])(?=[A-Z])", piece):
            norm = normalize_token_text(part)
            if norm:
                tokens.append(norm)
    return tuple(tokens)


def _extract_prompt_text_from_ocr(
    modal_ocr_words: Sequence[OcrWord],
    option_labels: Sequence[str],
) -> str:
    """Extract modal prompt text from OCR words while removing option button text."""
    normalized_words = [
        word
        for item in modal_ocr_words
        if (word := _normalize_ocr_word(item)) is not None
    ]
    if not normalized_words:
        return ""

    option_norm_set = {
        _normalize_option(opt) for opt in option_labels if _normalize_option(opt)
    }
    row_segments = _group_ocr_rows(normalized_words)
    prompt_segments: list[str] = []
    for row in row_segments:
        kept_in_row: list[str] = []
        for seg in row:
            clean_seg = " ".join(seg.split()).strip()
            if not clean_seg:
                continue
            if _normalize_option(clean_seg) in option_norm_set:
                continue
            kept_in_row.append(clean_seg)
        if kept_in_row:
            prompt_segments.append(" ".join(kept_in_row))

    prompt_text = " ".join(prompt_segments).strip()
    if not prompt_text or not option_labels:
        return prompt_text

    # Handle geometry-less word-by-word OCR input where multi-word options were
    # split across separate segments: strip trailing token runs matching options.
    prompt_tokens = list(_tokenize_structural_words(prompt_text))
    option_token_seqs = [
        list(_tokenize_structural_words(opt)) for opt in option_labels if opt.strip()
    ]
    option_token_seqs = [seq for seq in option_token_seqs if seq]
    changed = True
    while changed and prompt_tokens:
        changed = False
        for seq in option_token_seqs:
            seq_len = len(seq)
            if seq_len <= len(prompt_tokens) and prompt_tokens[-seq_len:] == seq:
                prompt_tokens = prompt_tokens[:-seq_len]
                changed = True
                break
    return " ".join(prompt_tokens)


def _intersect_ordered_tokens(
    card_tokens: Sequence[str],
    modal_tokens: Sequence[str],
) -> tuple[str, ...]:
    """Keep card prompt tokens that appear in the modal OCR prompt in order."""
    modal_counts: dict[str, int] = {}
    for tok in modal_tokens:
        modal_counts[tok] = modal_counts.get(tok, 0) + 1

    kept: list[str] = []
    for tok in card_tokens:
        remaining = modal_counts.get(tok, 0)
        if remaining > 0:
            kept.append(tok)
            modal_counts[tok] = remaining - 1
    return tuple(kept)


def _assert_branch_zero_phi(
    *,
    portal_origin: str,
    control_label: str,
    prompt_guard_tokens: Sequence[str],
    allowed_options: Sequence[str],
    chosen_option: str,
) -> None:
    """Verify no raw PHI or secret material enters a stored GuardedBranch."""
    guard_phrase = " ".join(prompt_guard_tokens)
    for label, text in (
        ("portal_origin", portal_origin),
        ("control_label", control_label),
        ("prompt_guard_tokens", guard_phrase),
        ("chosen_option", chosen_option),
    ):
        assert_zero_phi_value(text, label)
    for idx, opt in enumerate(allowed_options):
        assert_zero_phi_value(opt, f"allowed_options[{idx}]")

    payload = {
        "portal_origin": portal_origin,
        "control_label": control_label,
        "prompt_guard_tokens": list(prompt_guard_tokens),
        "allowed_options": list(allowed_options),
        "chosen_option": chosen_option,
    }
    unredacted = find_unredacted(payload)
    if unredacted:
        reasons = ", ".join(r.reason for r in unredacted[:3])
        raise ZeroPhiViolationError(
            f"Refused GuardedBranch: unredacted credential material detected ({reasons})."
        )


def splice_prepare_branch(
    table: LivingBranchTable,
    *,
    card: Mapping[str, Any],
    resolution_payload: Mapping[str, Any],
    modal_ocr_words: Sequence[OcrWord],
    remember_rule: bool = True,
) -> GuardedBranch:
    """Compile a signed PrepareResolution into a guarded conditional branch.

    Verifies the resolution SHA-256 digest via
    :func:`openadapt_flow.cloud_prepare_bridge.verify_resolution_digest`,
    verifies zero-PHI constraints on both the card and extracted branch guard,
    derives invariant structural prompt tokens plus the exact option set, and
    inserts the resulting :class:`GuardedBranch` into ``table`` when
    ``remember_rule`` is ``True``.
    """
    assert_prepare_card_zero_phi(card)

    verified_digest = verify_resolution_digest(resolution_payload)
    if verified_digest is None:
        raise ValueError(
            "Refused to splice unsigned PrepareResolution: "
            "payload_sha256 or digest_sha256 is required."
        )

    halt = pixel_prepare_card_to_form_halt(card)
    card_id = halt.halt_id

    nested_raw = resolution_payload.get("resolution")
    nested_resolution: Mapping[str, Any] = (
        nested_raw if isinstance(nested_raw, Mapping) else {}
    )
    resolution_card_id = str(
        resolution_payload.get("card_id") or nested_resolution.get("card_id") or ""
    ).strip()
    if resolution_card_id and resolution_card_id != card_id:
        raise ValueError(
            f"PrepareResolution card_id {resolution_card_id!r} does not match "
            f"PrepareCard card_id {card_id!r}."
        )

    decision = prepare_resolution_to_human_input(
        halt,
        resolution_payload,
        remember_as_candidate_rule=remember_rule,
    )
    if (
        decision.action != HumanDecisionAction.PROVIDE_VALUE
        or not decision.provided_value
    ):
        raise ValueError(
            "Cannot splice a rejected or empty PrepareResolution into LivingBranchTable."
        )

    slots = card.get("unresolved_slots")
    if not isinstance(slots, list) or not slots or not isinstance(slots[0], Mapping):
        raise ValueError("PrepareCard must contain at least one unresolved slot.")
    slot = slots[0]

    raw_allowed = slot.get("allowed_enum_options")
    if not isinstance(raw_allowed, list) or not raw_allowed:
        raise ValueError(
            "Cannot splice branch: PrepareCard slot must declare non-empty allowed_enum_options."
        )
    allowed_options = tuple(
        " ".join(str(opt).split()).strip() for opt in raw_allowed if str(opt).strip()
    )
    if not allowed_options:
        raise ValueError(
            "Cannot splice branch: PrepareCard allowed_enum_options are empty."
        )

    norm_to_canonical: dict[str, str] = {}
    for opt in allowed_options:
        norm = _normalize_option(opt)
        if norm in norm_to_canonical:
            raise ValueError(
                f"Cannot splice branch with ambiguous duplicate option label {opt!r}."
            )
        norm_to_canonical[norm] = opt
    option_set = tuple(sorted(norm_to_canonical.keys()))

    chosen_norm = _normalize_option(decision.provided_value)
    if chosen_norm not in norm_to_canonical:
        raise ValueError(
            f"Approved choice {decision.provided_value!r} is not in "
            f"PrepareCard allowed_enum_options {list(allowed_options)!r}."
        )
    chosen_option = norm_to_canonical[chosen_norm]

    card_reason = str(slot.get("reason") or "").strip()
    allows_redacted_slots = REDACTED.casefold() in card_reason.casefold()

    card_prompt_tokens = _tokenize_structural_words(card_reason)
    modal_prompt_text = _extract_prompt_text_from_ocr(modal_ocr_words, allowed_options)
    modal_prompt_tokens = _tokenize_structural_words(modal_prompt_text)

    prompt_template: tuple[str, ...] = ()
    slot_max_tokens: tuple[int, ...] = ()
    if allows_redacted_slots:
        # The card reason is the modal prompt with PHI replaced by redacted
        # markers.  Store it as a template: every other token must recur
        # exactly, and each slot is a bounded span sized from this modal.
        prompt_template = _tokenize_prompt_template(card_reason)
        guard_tokens = tuple(tok for tok in prompt_template if tok != SLOT_TOKEN)
        if len(guard_tokens) < _MIN_TEMPLATE_LITERALS:
            raise ValueError(
                "Cannot splice branch: the redacted PrepareCard reason has fewer "
                f"than {_MIN_TEMPLATE_LITERALS} fixed prompt tokens to guard on."
            )
        n_slots = sum(1 for tok in prompt_template if tok == SLOT_TOKEN)
        spans = _align_prompt_template(
            prompt_template, modal_prompt_tokens, (_MAX_SLOT_TOKENS,) * n_slots
        )
        if spans is None:
            raise ValueError(
                "Cannot splice branch: modal_ocr_words do not match the redacted "
                "PrepareCard reason token for token outside its redacted slots."
            )
        slot_max_tokens = tuple(
            min(_MAX_SLOT_TOKENS, span + _SLOT_SPAN_SLACK) for span in spans
        )
    else:
        guard_tokens = _intersect_ordered_tokens(
            card_prompt_tokens, modal_prompt_tokens
        )

    if not guard_tokens:
        raise ValueError(
            "Cannot splice branch: no invariant structural prompt guard tokens matched "
            "between PrepareCard reason and modal_ocr_words."
        )

    portal_origin = str(card.get("portal_origin") or "").strip()
    if not portal_origin:
        raise ValueError("PrepareCard must contain a non-empty portal_origin.")
    control_label = str(slot.get("control_label") or halt.field_label or "").strip()

    _assert_branch_zero_phi(
        portal_origin=portal_origin,
        control_label=control_label,
        prompt_guard_tokens=guard_tokens,
        allowed_options=allowed_options,
        chosen_option=chosen_option,
    )

    branch_seed = (
        f"{portal_origin.casefold()}|{' '.join(guard_tokens)}|"
        f"{' '.join(prompt_template)}|"
        f"{'|'.join(option_set)}|{int(allows_redacted_slots)}"
    )
    branch_id = f"branch_{hashlib.sha256(branch_seed.encode('utf-8')).hexdigest()[:12]}"

    branch = GuardedBranch(
        branch_id=branch_id,
        portal_origin=portal_origin,
        control_label=control_label,
        prompt_guard_tokens=guard_tokens,
        option_set=option_set,
        allowed_options=allowed_options,
        chosen_option=chosen_option,
        allows_redacted_slots=allows_redacted_slots,
        prompt_template=prompt_template,
        slot_max_tokens=slot_max_tokens,
        source_card_id=card_id,
        resolution_digest_sha256=verified_digest,
        operator_id=decision.actor_id,
        remembered=remember_rule,
    )
    if remember_rule:
        table.add(branch)
    return branch


def _prompt_guard_matches(
    branch: GuardedBranch,
    observed_prompt_tokens: tuple[str, ...],
) -> bool:
    """Check whether observed modal prompt tokens satisfy ``branch``'s guard."""
    if not branch.allows_redacted_slots:
        return observed_prompt_tokens == branch.prompt_guard_tokens
    if not branch.prompt_template:
        return False
    return (
        _align_prompt_template(
            branch.prompt_template,
            observed_prompt_tokens,
            branch.slot_max_tokens,
        )
        is not None
    )


def match_branch(
    table: LivingBranchTable,
    *,
    modal_ocr_words: Sequence[OcrWord],
    observed_options: Sequence[str],
    portal_origin: Optional[str] = None,
) -> Optional[GuardedBranch]:
    """Match a live modal strictly by structural prompt guard and exact option set.

    Returns the single matching :class:`GuardedBranch` only when the portal
    origin matches, the exact normalized option set matches, and the prompt
    matches the branch guard: token for token for static prompts, and token for
    token outside bounded redacted slots for redacted ones. Returns ``None``
    (safe halt to ``PrepareCard``) when ``portal_origin`` is missing, no branch
    matches, options differ, prompt wording changes, or more than one branch
    matches.
    """
    if not table.branches:
        return None
    origin_cf = (portal_origin or "").strip().casefold()
    if not origin_cf:
        return None

    clean_options = [
        " ".join(str(opt).split()).strip()
        for opt in observed_options
        if str(opt).strip()
    ]
    if not clean_options:
        return None

    norm_options = [_normalize_option(opt) for opt in clean_options]
    if len(set(norm_options)) != len(norm_options):
        return None
    observed_option_set = tuple(sorted(set(norm_options)))

    prompt_text = _extract_prompt_text_from_ocr(modal_ocr_words, clean_options)
    observed_prompt_tokens = _tokenize_structural_words(prompt_text)
    if not observed_prompt_tokens:
        return None

    matches: list[GuardedBranch] = []
    for branch in table.branches:
        if branch.portal_origin.strip().casefold() != origin_cf:
            continue
        if branch.option_set != observed_option_set:
            continue
        if _prompt_guard_matches(branch, observed_prompt_tokens):
            matches.append(branch)

    if len(matches) != 1:
        return None
    return matches[0]


__all__ = [
    "DEFAULT_PRUNE_MIN_MATCH_SCORE",
    "GuardedBranch",
    "LivingBranchTable",
    "PruningReport",
    "SLOT_TOKEN",
    "match_branch",
    "prune_coincidences_from_two_runs",
    "splice_prepare_branch",
]
