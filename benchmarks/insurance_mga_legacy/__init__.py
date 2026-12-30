"""Meridian Specialty MGA: a synthetic legacy commission system with known-correct outputs."""

from .engine import (
    RULES,
    Hierarchy,
    Obligation,
    Party,
    PolicyTransaction,
    Rule,
    Settlement,
    SponsorLinkError,
    TransactionType,
    UplineLink,
    settle,
)

__version__ = "0.1.0"

__all__ = [
    "RULES",
    "Hierarchy",
    "Obligation",
    "Party",
    "PolicyTransaction",
    "Rule",
    "Settlement",
    "SponsorLinkError",
    "TransactionType",
    "UplineLink",
    "settle",
]
