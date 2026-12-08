"""How well a save was checked: one ladder, the check level.

Flow has older scales for the same question, each with its own numbers and
direction. :class:`CheckLevel` is the one ladder they all map onto. Higher is
stronger, and the names are the contract; the numbers are only for sorting.

====  ==========================  ==========================================
Level Name                        Meaning
====  ==========================  ==========================================
5     ``counterparty_confirmed``  The other party (payer, registry,
                                  recipient) confirmed it received the value.
4     ``system_of_record``        Read back without the UI: API, database,
                                  FHIR, GraphQL, file, or an export of
                                  committed data made by a separate process.
3     ``separate_session``        Read back through the app's own screens in
                                  a separately signed-in, read-only session.
2     ``reopened``                The acting session closed the record,
                                  reopened it by its identity fields and read
                                  it again.
1     ``same_screen``             Only the acting screen confirms it.
0     ``unchecked``               Nothing confirmed it.
====  ==========================  ==========================================

Published values keep their wire numbers and map through this module:

- ``VerificationTier`` (lower is stronger): 1 is ``system_of_record``, 2
  ``separate_session``, 3 ``reopened``, 4 ``same_screen``.
- Seal ``OracleTier`` (higher is stronger): 0 ``VISUAL`` is ``same_screen``
  (a Seal does not say whether the screen was reopened), 1 ``separate_session``,
  2 ``system_of_record``, 3 ``counterparty_confirmed``.
- RFC-0002 ``verification_tier`` labels are a coarse rollup:
  ``independent_readback`` is levels 4 and 5, ``screen_readback`` levels 1 to
  3, ``unchecked`` level 0.

When a save or record has several checks, the weakest level wins.

Receipt words and the basis
---------------------------

A receipt names its outcome with one word, chosen by :func:`outcome_word`
from the level and the basis (who produced the evidence, not its type). The
baseline is the check a careful person does after a save; stronger evidence
is a stronger basis on the same word, not a better word.

- ``VERIFIED``: levels 1 to 4, always with a basis that reaches exactly that
  level.

  - Level 1, ``post_save_screen``: after the save the form left edit mode,
    no error is shown, and every intended value was read on the screen,
    field by field, and matched. :func:`post_save_screen_basis` decides it
    from a :class:`ScreenCheck`. A banner or toast alone never qualifies, and
    a field that was not read means no basis.
  - Level 2, ``reopened_record``: the same field-by-field check after the
    acting session reopened the record.
  - Level 3, ``separate_session`` or ``fresh_reload`` (a new navigation in
    the acting session that is proven to have fetched from the server: the
    request was sent with the cache bypassed and the response shows no
    cache, with the request kept as evidence).
  - Level 4, ``system_api`` (a cache-bypassed, version-checked API read),
    ``activity_log`` (the system's own log), ``db_frame`` (a database read of
    the record and its frame) or ``owned_connection`` (a connection the
    verifier owns, such as its own SQL or file read).

  It means "as of the read-back time, the read-back showed this value",
  never "persisted". A run or policy can require a stronger level (the
  ``minimum`` argument); a check below it is not ``VERIFIED``.
- ``CONFIRMED``: level 5, the counterparty acknowledged the item.
- ``ATTESTED``: an operator confirmed it.
- ``RECORDED``: the receipt records the run and claims no check. A check that
  did not confirm, a level 1 or 2 read without its basis (a field not read,
  no proof the form closed without an error, or only a banner), or a read
  below the run's required level is ``RECORDED``.
- ``SHOWN``: the older word for a level 1 or 2 re-read of the acting screen.
  No producer writes it any more. Receipts that carry it still parse and
  verify; :data:`LEGACY_WORDS` names it so tools can label it as the older
  format.

``openadapt_types.evidence_scope`` builds the receipt block that states the
level, basis, word and what the evidence did not cover.

This module imports only the standard library, so the contracts and the Flow
runtime can both use it. ``openadapt_flow.check_level`` re-exports it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import IntEnum
from typing import Iterable, Literal, Optional

__all__ = [
    "BASES",
    "Basis",
    "CheckLevel",
    "CONFIRMED_WORD",
    "INDEPENDENT_LEVELS",
    "LEGACY_WORDS",
    "OUTCOME_WORDS",
    "SCREEN_BASES",
    "ScreenCheck",
    "OutcomeWord",
    "ReadbackLabel",
    "VERIFIED_LEVELS",
    "VERIFIED_WORD",
    "from_effect_strength",
    "from_oracle_tier",
    "from_verification_tier",
    "level_for_basis",
    "outcome_word",
    "post_save_screen_basis",
    "screen_basis_for",
    "to_effect_strength",
    "to_oracle_tier",
    "to_readback_label",
    "to_verification_tier",
    "weakest",
]

#: The RFC-0002 ``verification_tier`` labels (``assurance.Assurance``).
ReadbackLabel = Literal["independent_readback", "screen_readback", "unchecked"]


class CheckLevel(IntEnum):
    """How well a save was checked. Higher is stronger."""

    UNCHECKED = 0
    SAME_SCREEN = 1
    REOPENED = 2
    SEPARATE_SESSION = 3
    SYSTEM_OF_RECORD = 4
    COUNTERPARTY_CONFIRMED = 5

    @property
    def label(self) -> str:
        """The level's name, for example ``system_of_record``."""

        return self.name.lower()

    @classmethod
    def from_label(cls, label: str) -> "CheckLevel":
        """The level named ``label``; raises ``ValueError`` for any other."""

        try:
            return cls[label.upper()]
        except KeyError:
            raise ValueError(f"unknown check level {label!r}") from None


#: ``VerificationTier`` value (lower is stronger) to check level.
_FROM_VERIFICATION_TIER: dict[int, CheckLevel] = {
    1: CheckLevel.SYSTEM_OF_RECORD,
    2: CheckLevel.SEPARATE_SESSION,
    3: CheckLevel.REOPENED,
    4: CheckLevel.SAME_SCREEN,
}

#: Seal ``OracleTier`` value (higher is stronger) to check level.
_FROM_ORACLE_TIER: dict[int, CheckLevel] = {
    0: CheckLevel.SAME_SCREEN,
    1: CheckLevel.SEPARATE_SESSION,
    2: CheckLevel.SYSTEM_OF_RECORD,
    3: CheckLevel.COUNTERPARTY_CONFIRMED,
}


def from_verification_tier(
    tier: Optional[int], *, confirmed: bool = True
) -> CheckLevel:
    """The check level of one effect check by ``VerificationTier``.

    An unconfirmed check, or one with no tier, is ``unchecked``: a halted or
    unverifiable write was not shown to have persisted, whatever verifier ran.
    Raises ``ValueError`` for a number that is not a ``VerificationTier``.
    """

    if not confirmed or tier is None:
        return CheckLevel.UNCHECKED
    try:
        return _FROM_VERIFICATION_TIER[int(tier)]
    except KeyError:
        raise ValueError(f"unknown verification tier {tier!r}") from None


def from_oracle_tier(tier: int) -> CheckLevel:
    """The check level of a Seal ``OracleTier``.

    Raises ``ValueError`` for a number that is not an ``OracleTier``.
    """

    try:
        return _FROM_ORACLE_TIER[int(tier)]
    except KeyError:
        raise ValueError(f"unknown oracle tier {tier!r}") from None


def to_readback_label(level: CheckLevel) -> ReadbackLabel:
    """The RFC-0002 ``verification_tier`` label for ``level``."""

    if level >= CheckLevel.SYSTEM_OF_RECORD:
        return "independent_readback"
    if level >= CheckLevel.SAME_SCREEN:
        return "screen_readback"
    return "unchecked"


def weakest(levels: Iterable[CheckLevel]) -> CheckLevel:
    """The weakest of ``levels``; ``unchecked`` when there are none."""

    return min(levels, default=CheckLevel.UNCHECKED)


# -- the inverse maps ----------------------------------------------------------

#: Check level to ``VerificationTier`` (lower is stronger). Levels 0 and 5
#: have no Flow tier.
_TO_VERIFICATION_TIER: dict[CheckLevel, int] = {
    level: tier for tier, level in _FROM_VERIFICATION_TIER.items()
}

#: Check level to Seal ``OracleTier``. ``reopened`` reads through the acting
#: session's screens, so it is ``VISUAL`` like ``same_screen``.
_TO_ORACLE_TIER: dict[CheckLevel, int] = {
    CheckLevel.UNCHECKED: 0,
    CheckLevel.SAME_SCREEN: 0,
    CheckLevel.REOPENED: 0,
    CheckLevel.SEPARATE_SESSION: 1,
    CheckLevel.SYSTEM_OF_RECORD: 2,
    CheckLevel.COUNTERPARTY_CONFIRMED: 3,
}

#: Execute ``EffectStrengthV1`` names. Each name's rank is its check level.
_EFFECT_STRENGTH: dict[str, CheckLevel] = {
    "immediate_screen_confirmation": CheckLevel.SAME_SCREEN,
    "persisted_state_reacquisition": CheckLevel.REOPENED,
    "independent_session": CheckLevel.SEPARATE_SESSION,
    "independent_system_of_record": CheckLevel.SYSTEM_OF_RECORD,
}


def to_verification_tier(level: CheckLevel) -> Optional[int]:
    """The ``VerificationTier`` for ``level``; None for levels 0 and 5."""

    return _TO_VERIFICATION_TIER.get(CheckLevel(level))


def to_oracle_tier(level: CheckLevel) -> int:
    """The Seal ``OracleTier`` for ``level`` (0 below ``separate_session``)."""

    return _TO_ORACLE_TIER[CheckLevel(level)]


def from_effect_strength(name: object) -> CheckLevel:
    """The check level of an Execute effect strength; ``unchecked`` if unknown."""

    value = getattr(name, "value", name)
    return _EFFECT_STRENGTH.get(value, CheckLevel.UNCHECKED)  # type: ignore[arg-type]


def to_effect_strength(level: CheckLevel) -> Optional[str]:
    """The Execute effect strength name for ``level``; None for levels 0 and 5."""

    for name, mapped in _EFFECT_STRENGTH.items():
        if mapped == level:
            return name
    return None


# -- the basis and the receipt word ---------------------------------------------

#: Who produced the evidence for a ``VERIFIED`` read-back.
Basis = Literal[
    "post_save_screen",
    "reopened_record",
    "separate_session",
    "fresh_reload",
    "system_api",
    "activity_log",
    "db_frame",
    "owned_connection",
]
BASES: tuple[Basis, ...] = (
    "post_save_screen",
    "reopened_record",
    "separate_session",
    "fresh_reload",
    "system_api",
    "activity_log",
    "db_frame",
    "owned_connection",
)
#: The bases a screen check earns (levels 1 and 2). Only
#: :func:`post_save_screen_basis` hands them out.
SCREEN_BASES: tuple[Basis, ...] = ("post_save_screen", "reopened_record")
_BASIS_LEVEL: dict[str, CheckLevel] = {
    "post_save_screen": CheckLevel.SAME_SCREEN,
    "reopened_record": CheckLevel.REOPENED,
    "separate_session": CheckLevel.SEPARATE_SESSION,
    "fresh_reload": CheckLevel.SEPARATE_SESSION,
    "system_api": CheckLevel.SYSTEM_OF_RECORD,
    "activity_log": CheckLevel.SYSTEM_OF_RECORD,
    "db_frame": CheckLevel.SYSTEM_OF_RECORD,
    "owned_connection": CheckLevel.SYSTEM_OF_RECORD,
}

#: The receipt outcome words. ``SHOWN`` is kept so older receipts parse.
OutcomeWord = Literal["VERIFIED", "SHOWN", "CONFIRMED", "ATTESTED", "RECORDED"]
VERIFIED_WORD: OutcomeWord = "VERIFIED"
CONFIRMED_WORD: OutcomeWord = "CONFIRMED"
OUTCOME_WORDS: tuple[OutcomeWord, ...] = (
    "VERIFIED",
    "SHOWN",
    "CONFIRMED",
    "ATTESTED",
    "RECORDED",
)
#: Words older receipts carry that no producer writes any more.
LEGACY_WORDS: frozenset[str] = frozenset({"SHOWN"})
#: The levels a ``VERIFIED`` word may name (each with its basis).
VERIFIED_LEVELS: tuple[CheckLevel, ...] = (
    CheckLevel.SAME_SCREEN,
    CheckLevel.REOPENED,
    CheckLevel.SEPARATE_SESSION,
    CheckLevel.SYSTEM_OF_RECORD,
)
#: The levels whose read does not go through the acting session's screens.
INDEPENDENT_LEVELS: tuple[CheckLevel, ...] = (
    CheckLevel.SEPARATE_SESSION,
    CheckLevel.SYSTEM_OF_RECORD,
)


_SCREEN_CHECK_KEYS = frozenset(
    {
        "fields_intended",
        "fields_read",
        "fields_matched",
        "left_edit_mode",
        "error_shown",
        "banner_only",
        "reopened",
    }
)


@dataclass(frozen=True)
class ScreenCheck:
    """What a post-save screen check saw, for one save.

    ``fields_intended``: the values the save meant to write.
    ``fields_read``: how many of them were read on the screen, field by
    field (not found in a banner or toast).
    ``fields_matched``: how many of those read values matched exactly.
    ``left_edit_mode``: the form or editor closed after the save (True),
    stayed open (False), or nobody looked (None).
    ``error_shown``: an error was on the screen (True), none was (False), or
    nobody looked (None).
    ``banner_only``: the only sign of the save was a banner, toast or
    "saved" message.
    ``reopened``: the acting session reopened the record before reading.
    """

    fields_intended: int
    fields_read: int
    fields_matched: int
    left_edit_mode: Optional[bool]
    error_shown: Optional[bool]
    banner_only: bool = False
    reopened: bool = False

    def __post_init__(self) -> None:
        for name in ("fields_intended", "fields_read", "fields_matched"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} must be a count, not {value!r}")
        for name in ("left_edit_mode", "error_shown"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, bool):
                raise ValueError(f"{name} must be True, False or None")
        for name in ("banner_only", "reopened"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be True or False")

    @property
    def complete(self) -> bool:
        """Every intended value was read and matched, with the form closed
        and no error shown."""

        return (
            self.fields_intended >= 1
            and self.fields_read == self.fields_intended
            and self.fields_matched == self.fields_intended
            and self.left_edit_mode is True
            and self.error_shown is False
            and self.banner_only is False
        )

    @property
    def fields_not_read(self) -> bool:
        """Some intended value was not read on the screen."""

        return not (
            self.fields_intended >= 1 and self.fields_read >= self.fields_intended
        )

    @classmethod
    def from_mapping(cls, data: object) -> Optional["ScreenCheck"]:
        """The check a ``screen_check`` mapping records; None when it is not
        one (a missing or mistyped key)."""

        if not isinstance(data, Mapping):
            return None
        if set(data) - _SCREEN_CHECK_KEYS:
            return None
        counts: list[int] = []
        for key in ("fields_intended", "fields_read", "fields_matched"):
            value = data.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                return None
            counts.append(value)
        flags: list[Optional[bool]] = []
        for key in ("left_edit_mode", "error_shown"):
            flag = data.get(key)
            if flag is not None and not isinstance(flag, bool):
                return None
            flags.append(flag)
        extra: list[bool] = []
        for key in ("banner_only", "reopened"):
            mark = data.get(key, False)
            if not isinstance(mark, bool):
                return None
            extra.append(mark)
        return cls(
            fields_intended=counts[0],
            fields_read=counts[1],
            fields_matched=counts[2],
            left_edit_mode=flags[0],
            error_shown=flags[1],
            banner_only=extra[0],
            reopened=extra[1],
        )


def post_save_screen_basis(check: Optional[ScreenCheck]) -> Optional[Basis]:
    """The basis a screen check earns, or None when it earns none.

    ``post_save_screen`` (level 1), or ``reopened_record`` (level 2) when the
    acting session reopened the record first, only when :attr:`ScreenCheck.complete`
    holds. Anything less (a field not read or not matching, the form still
    open, an error, nobody looked, or only a banner) earns no basis.
    """

    if not isinstance(check, ScreenCheck) or not check.complete:
        return None
    return "reopened_record" if check.reopened else "post_save_screen"


def screen_basis_for(level: CheckLevel, checks: Iterable[object]) -> Optional[Basis]:
    """The basis a level 1 or 2 result earns from one screen check per save.

    ``checks`` holds one :class:`ScreenCheck` (or a ``screen_check`` mapping)
    for each save the result covers; the caller passes exactly one per save.
    The basis is earned only when there is at least one, every one is
    complete, and every one reaches ``level`` (a reopen check also reaches
    level 1). Then it is the basis of ``level``: ``post_save_screen`` at
    level 1, ``reopened_record`` at level 2. None otherwise.
    """

    level = CheckLevel(level)
    if level not in (CheckLevel.SAME_SCREEN, CheckLevel.REOPENED):
        return None
    items = list(checks)
    if not items:
        return None
    for item in items:
        check = (
            item if isinstance(item, ScreenCheck) else ScreenCheck.from_mapping(item)
        )
        basis = post_save_screen_basis(check)
        if basis is None or _BASIS_LEVEL[basis] < level:
            return None
    return "post_save_screen" if level is CheckLevel.SAME_SCREEN else "reopened_record"


def level_for_basis(basis: str) -> CheckLevel:
    """The check level ``basis`` reaches; raises ``ValueError`` for others."""

    try:
        return _BASIS_LEVEL[basis]
    except (KeyError, TypeError):
        raise ValueError(f"unknown basis {basis!r}") from None


def outcome_word(
    level: CheckLevel,
    basis: Optional[str] = None,
    *,
    confirmed: bool = True,
    attested: bool = False,
    minimum: CheckLevel = CheckLevel.SAME_SCREEN,
) -> OutcomeWord:
    """The receipt word for one check, the same on every path.

    ``level`` is the level the check reached, ``basis`` who produced the
    evidence, ``confirmed`` whether the read-back matched, ``attested``
    whether an operator confirmed it, and ``minimum`` the weakest level the
    run or its policy accepts for ``VERIFIED`` (``same_screen`` by default;
    a regulated policy raises it to ``separate_session``).

    A level 1 to 4 check is ``VERIFIED`` only with a basis that reaches that
    exact level, at or above ``minimum``. A basis that names a different
    level is a producer bug and raises ``ValueError``; a missing basis fails
    closed to ``RECORDED``. This function never returns ``SHOWN``.
    """

    level = CheckLevel(level)
    if basis is not None and level_for_basis(basis) != level:
        raise ValueError(f"basis {basis!r} does not reach level {level.label}")
    if not confirmed:
        return "ATTESTED" if attested else "RECORDED"
    if level is CheckLevel.COUNTERPARTY_CONFIRMED:
        return "CONFIRMED"
    if level in VERIFIED_LEVELS:
        floor = max(CheckLevel(minimum), CheckLevel.SAME_SCREEN)
        if basis is not None and level >= floor:
            return "VERIFIED"
    return "ATTESTED" if attested else "RECORDED"
