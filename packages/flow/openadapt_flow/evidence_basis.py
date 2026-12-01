"""The basis of a read-back: who produced the evidence, on every Flow path.

The check level (:mod:`openadapt_types.check_level`) says how strong a check
was; the basis says who produced its evidence. Flow has three paths that
grade a save (the runtime's effect checks, ``verify-run`` and the ``tx``
commit engine). Each maps its evidence here, so the same evidence gets the
same level, basis and receipt word whichever path produced it:

- a separate signed-in session (Flow tier 2) is level 3, basis
  ``separate_session``;
- a verifier's own read of the system of record (tier 1) is level 4, basis
  ``db_frame`` for a SQL read and ``owned_connection`` otherwise;
- the ``tx`` engine's cache-bypassed, version-checked API read is level 4,
  basis ``system_api`` (:mod:`openadapt_flow.tx.api_readback`);
- an atomic SQLite row read by the ``tx`` engine is level 4, basis
  ``owned_connection``;
- tiers 3 and 4 (the acting session's screen) earn a basis only from a
  complete post-save screen check (:class:`~openadapt_types.check_level.ScreenCheck`):
  the form left edit mode, no error is shown, and every intended value was
  read field by field and matched. Then it is ``post_save_screen`` at level 1,
  or ``reopened_record`` at level 2. The tier alone never earns it: other
  evidence also lands at tier 4 (a server's answer, an artifact's default
  provenance), so without the per-save record the check is ``RECORDED``.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Optional, Sequence

from openadapt_flow.check_level import (
    Basis,
    CheckLevel,
    from_verification_tier,
    to_verification_tier,
)

__all__ = [
    "SQL_KINDS",
    "basis_for_tier",
    "evidence_scope_for_run",
    "level_and_basis",
    "screen_basis",
]

#: Verifier kinds that read the database directly.
SQL_KINDS = frozenset({"sql"})


def basis_for_tier(tier: Optional[int], kinds: Iterable[str] = ()) -> Optional[Basis]:
    """The basis of a confirmed check at Flow ``tier`` by verifiers ``kinds``.

    None for tiers 3 and 4, for no tier, and for any unknown tier.
    """

    try:
        level = from_verification_tier(tier)
    except ValueError:
        return None
    if level is CheckLevel.SEPARATE_SESSION:
        return "separate_session"
    if level is CheckLevel.SYSTEM_OF_RECORD:
        names = {str(kind).strip().lower() for kind in kinds}
        if names and names <= SQL_KINDS:
            return "db_frame"
        return "owned_connection"
    return None


def level_and_basis(
    tier: Optional[int], *, confirmed: bool, kinds: Iterable[str] = ()
) -> tuple[CheckLevel, Optional[Basis]]:
    """The check level and basis of one check (``unchecked`` and None when
    it did not confirm)."""

    try:
        level = from_verification_tier(tier, confirmed=confirmed)
    except ValueError:
        return CheckLevel.UNCHECKED, None
    if level is CheckLevel.UNCHECKED:
        return level, None
    return level, basis_for_tier(tier, kinds)


def screen_basis(
    level: CheckLevel,
    checks: Mapping[str, Any],
    saves: Sequence[Mapping[str, Any]],
) -> Optional[Basis]:
    """The basis a level 1 or 2 run earns from its saves' screen checks.

    ``checks`` maps a save's ``step_id`` to its
    :class:`~openadapt_types.check_level.ScreenCheck` (or a mapping of one);
    ``saves`` is the report's ``readback["saves"]``. Every save checked at
    level 1 or 2 needs its own check, keyed by its ``step_id``, that is
    complete and reaches that save's level; a save checked at level 3 or 4
    needs none, and a check given for it is ignored. A repeated ``step_id``
    or a save below level 1 earns nothing. The rule for each
    check is ``openadapt_types.check_level.screen_basis_for``. None when the
    installed ``openadapt-types`` predates the screen bases.
    """

    try:
        from openadapt_types.check_level import (  # type: ignore[attr-defined]
            screen_basis_for,
        )
    except ImportError:  # pragma: no cover - older openadapt-types
        return None
    level = CheckLevel(level)
    if level not in (CheckLevel.SAME_SCREEN, CheckLevel.REOPENED):
        return None
    if not isinstance(checks, Mapping) or not saves:
        return None
    seen: set[str] = set()
    screen_steps: set[str] = set()
    for save in saves:
        if not isinstance(save, Mapping):
            return None
        step = save.get("step_id")
        try:
            save_level = CheckLevel.from_label(str(save.get("checked_how")))
        except ValueError:
            return None
        if not isinstance(step, str) or step in seen or save_level < level:
            return None
        seen.add(step)
        if save_level >= CheckLevel.SEPARATE_SESSION:
            continue
        screen_steps.add(step)
        if step not in checks or screen_basis_for(save_level, [checks[step]]) is None:
            return None
    # Checks on saves read at level 3 or 4 are not needed and are ignored.
    return screen_basis_for(level, [checks[step] for step in screen_steps])  # type: ignore[no-any-return]


def evidence_scope_for_run(
    readback: Optional[Mapping[str, Any]],
    outcome: str,
    *,
    read_back_at: Optional[str] = None,
    screen_checks: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """The evidence-scope block for a Flow run, from its ``report.json``.

    ``readback`` is the report's ``readback`` block
    (:func:`openadapt_flow.readback_ladder.summarize_report`), or None for a
    run that made no save; ``outcome`` is the run's ``ExecutionOutcome``
    value. The receipt for the run (``record/run/v1``) carries this block as
    ``evidence_scope``. Only a ``VERIFIED`` run names a basis, so only a
    ``VERIFIED`` run gets the word ``VERIFIED``. A level 1 or 2 run names
    ``post_save_screen`` or ``reopened_record`` only with one complete
    ``screen_checks`` entry, keyed by ``step_id``, for each screen-level
    save in ``readback["saves"]``
    (:func:`screen_basis`); without them it is ``RECORDED``, also under an
    ``openadapt-types`` that predates the screen bases.
    """

    from openadapt_types.check_level import VERIFIED_WORD
    from openadapt_types.evidence_scope import build_evidence_scope

    level = CheckLevel.UNCHECKED
    minimum = CheckLevel.SEPARATE_SESSION
    if isinstance(readback, Mapping):
        try:
            level = CheckLevel.from_label(str(readback.get("checked_how")))
            minimum = CheckLevel.from_label(
                str(readback.get("minimum") or minimum.label)
            )
        except ValueError:
            level = CheckLevel.UNCHECKED
    verified = str(outcome).upper() == VERIFIED_WORD
    # Checks are keyed by step_id; any other shape earns nothing.
    if not isinstance(screen_checks, Mapping):
        screen_checks = {}
    saves = readback.get("saves") if isinstance(readback, Mapping) else None
    basis: Optional[Basis] = None
    if verified:
        basis = basis_for_tier(to_verification_tier(level))
        if basis is None and isinstance(saves, list):
            basis = screen_basis(level, screen_checks or {}, saves)
    screen = level in (CheckLevel.SAME_SCREEN, CheckLevel.REOPENED)
    # Only the checks of saves read at level 1 or 2 count; a check given for
    # a save read at level 3 or 4 is not needed and is ignored.
    screen_steps = {
        str(s.get("step_id"))
        for s in saves or ()
        if isinstance(s, Mapping)
        and str(s.get("checked_how")) in ("same_screen", "reopened")
    }
    relevant = [check for step, check in screen_checks.items() if step in screen_steps]
    extra: dict[str, Any] = {}
    if basis is not None and screen:
        extra["screen_checks"] = relevant
    return build_evidence_scope(
        level,
        basis=basis,
        # ``checked_how`` is the weakest save's level and is ``unchecked``
        # when any save did not confirm, so any higher level confirmed. A
        # screen read without its basis claims no check (never the older
        # ``SHOWN``, whatever openadapt-types is installed).
        confirmed=level > CheckLevel.UNCHECKED and not (screen and basis is None),
        minimum=minimum,
        read_back_at=read_back_at if level > CheckLevel.UNCHECKED else None,
        not_covered=(
            "changes_after_read_back",
            *(("fields_not_read",) if _any_field_not_read(relevant) else ()),
            # A run report records no per-read time yet.
            *(("read_back_time",) if read_back_at is None else ()),
        ),
        **extra,
    )


def _any_field_not_read(checks: Sequence[Any]) -> bool:
    """Whether a screen check says an intended value was not read."""

    try:
        from openadapt_types.check_level import ScreenCheck  # type: ignore[attr-defined]
    except ImportError:  # pragma: no cover - older openadapt-types
        return False
    for item in checks:
        check = (
            item if isinstance(item, ScreenCheck) else ScreenCheck.from_mapping(item)
        )
        if check is None or check.fields_not_read:
            return True
    return False
