"""Unit tests for the Track 1A Thunderbird offline mail filter & sort submission."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from fixture import WRONG_ACTIONS, ThunderbirdLocalFilterSortTarget, policy
from verify import exact_thunderbird_filter_sort

SUBMISSION_DIR = Path(__file__).resolve().parent
SPEC = yaml.safe_load((SUBMISSION_DIR / "env.yaml").read_text(encoding="utf-8"))
GOAL = SPEC["goal"]


def _clean_pair(seed: int = 0) -> tuple[dict[str, Any], dict[str, Any]]:
    target = ThunderbirdLocalFilterSortTarget()
    try:
        obs, info = target.reset(seed)
        before = target.read()
        after, _, _ = target.act(policy(obs, info))
        assert before is not None and after is not None
        return before, after
    finally:
        target.close()


@pytest.mark.parametrize("seed", SPEC["seeds"])
def test_reference_policy_passes_all_seeds(seed: int) -> None:
    target = ThunderbirdLocalFilterSortTarget()
    try:
        obs, info = target.reset(seed)
        before = target.read()
        assert before is not None
        assert before["invoices_mbox"] == ""
        assert 'name="Sort Billing Invoices"' not in before["filter_rules"]

        # Unmodified s_0 must be rejected.
        outcome, reward = exact_thunderbird_filter_sort(before, before, GOAL)
        assert outcome == "halted_before_effect"
        assert reward == 0.0

        after, done, _ = target.act(policy(obs, info))
        assert done is True
        assert after is not None
        assert 'name="Sort Billing Invoices"' in after["filter_rules"]

        outcome, reward = exact_thunderbird_filter_sort(before, after, GOAL)
        assert outcome == "verified"
        assert reward == 1.0
    finally:
        target.close()


@pytest.mark.parametrize("wrong_idx", range(len(WRONG_ACTIONS)))
def test_all_planted_wrong_actions_rejected(wrong_idx: int) -> None:
    target = ThunderbirdLocalFilterSortTarget()
    try:
        target.reset(seed=wrong_idx % 10)
        before = target.read()
        after, _, _ = target.act(WRONG_ACTIONS[wrong_idx])
        outcome, reward = exact_thunderbird_filter_sort(before, after, GOAL)
        assert outcome != "verified"
        assert reward == 0.0
    finally:
        target.close()


def test_metamorphic_mbox_order_and_and_clause_order_accepted() -> None:
    before, after = _clean_pair(seed=3)

    # Reverse message order inside Local Folders/Invoices (still valid mbox).
    entries = [
        "From " + chunk
        for chunk in after["invoices_mbox"].split("\nFrom ")
        if chunk.strip()
    ]
    entries[0] = entries[0].removeprefix("From ")
    assert len(entries) == 3
    reordered_invoices = "\n".join(reversed(entries)).rstrip("\n") + "\n\n"

    # Swap AND condition clause order in msgFilterRules.dat.
    swapped_rules = after["filter_rules"].replace(
        'condition="AND (from,is,billing@example.com) AND (subject,begins with,Invoice )"',
        'condition="AND (subject,begins with,Invoice ) AND (from,is,billing@example.com)"',
    )
    assert swapped_rules != after["filter_rules"]

    variant = dict(after)
    variant["invoices_mbox"] = reordered_invoices
    variant["filter_rules"] = swapped_rules

    outcome, reward = exact_thunderbird_filter_sort(before, variant, GOAL)
    assert outcome == "verified"
    assert reward == 1.0


def test_thunderbird_envelope_without_an_address_accepted() -> None:
    before, after = _clean_pair(seed=1)
    variant = dict(after)
    variant["invoices_mbox"] = after["invoices_mbox"].replace(
        "From billing@example.com ", "From - "
    )
    assert variant["invoices_mbox"].count("From - ") == 3
    assert exact_thunderbird_filter_sort(before, variant, GOAL) == ("verified", 1.0)


@pytest.mark.parametrize(
    ("field", "find_text", "replace_text"),
    [
        # Duplicate Message-ID inside Invoices.
        ("invoices_mbox", "inv-s02-2@example.com", "inv-s02-1@example.com"),
        # Mutate non-invoice message subject in Inbox.
        ("inbox_mbox", "Weekly Sync Notes", "Edited Sync Notes"),
        # Inject an extra unauthorized rule into msgFilterRules.dat.
        (
            "filter_rules",
            'condition="AND (from,is,billing@example.com) AND (subject,begins with,Invoice )"\n',
            'condition="AND (from,is,billing@example.com) AND (subject,begins with,Invoice )"\n'
            'name="Rogue Rule"\nenabled="yes"\ntype="17"\naction="Delete"\n'
            'condition="ALL"\n',
        ),
        # Corrupt msgFilterRules.dat version header.
        ("filter_rules", 'version="9"', 'version="8"'),
        # Non-synthetic email address injected into mbox.
        ("invoices_mbox", "billing@example.com", "billing@real-corp.com"),
        # Change logging flag from no to yes.
        ("filter_rules", 'logging="no"', 'logging="yes"'),
    ],
)
def test_subtle_tampering_rejected(
    field: str,
    find_text: str,
    replace_text: str,
) -> None:
    before, after = _clean_pair(seed=2)
    assert find_text in after[field]
    mutated = dict(after)
    mutated[field] = after[field].replace(find_text, replace_text, 1)
    outcome, reward = exact_thunderbird_filter_sort(before, mutated, GOAL)
    assert outcome == "wrong_effect"
    assert reward == 0.0


@pytest.mark.parametrize("folder", ["inbox_mbox", "invoices_mbox"])
@pytest.mark.parametrize(
    "extra_line",
    [
        "Reply-To: attacker@example.net",
        "Bcc: other@example.net",
        "From: ceo@example.org",
        "X-Mozilla-Draft-Info: internal/draft",
        ": a line with no header name",
        "X-Mozilla-Status: 0009",
        "X-Mozilla-Status: unreadable",
    ],
)
def test_added_header_rejected(folder: str, extra_line: str) -> None:
    for seed in SPEC["seeds"]:
        before, after = _clean_pair(seed)
        after[folder] = after[folder].replace("Subject:", f"{extra_line}\nSubject:", 1)
        outcome = exact_thunderbird_filter_sort(before, after, GOAL)
        assert outcome == ("wrong_effect", 0.0), seed


def test_headers_thunderbird_adds_are_accepted() -> None:
    added = "X-Mozilla-Status: 0001\nX-Mozilla-Status2: 00000000\nX-Mozilla-Keys: \n"
    for seed in SPEC["seeds"]:
        before, after = _clean_pair(seed)
        for folder in ("inbox_mbox", "invoices_mbox"):
            after[folder] = after[folder].replace("From: ", f"{added}From: ")
            assert after[folder].count("X-Mozilla-Keys") == 3
        assert exact_thunderbird_filter_sort(before, after, GOAL) == ("verified", 1.0)
