"""Regression tests for the Commons tasks that save to SQLite (Odoo and ERPNext)."""

from __future__ import annotations

import copy
import sqlite3
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import commons_ci_gate as gate  # noqa: E402

SUBMISSIONS = REPO_ROOT / "commons" / "submissions"
ODOO = "odoo-vendor-invoice-entry-v1"
ERPNEXT = "erpnext-po-approval-reconcile-v1"
SEEDS = range(10)
Outcome = tuple[str, float | None]


@pytest.fixture
def odoo() -> Iterator[gate.Track1AEnvironment]:
    env, _, _ = gate.load_track_1a_env(SUBMISSIONS / ODOO)
    with env:
        yield env


def _save(env: gate.Track1AEnvironment, seed: int, action: dict[str, Any]) -> Any:
    """Reset, act, and return the states read before and after."""
    env.reset(seed=seed)
    after, _, _ = env._target.act(action)
    return env._before, after


def _verify(env: gate.Track1AEnvironment, before: Any, after: Any) -> Outcome:
    return env._verify(before, after, env._goal)


@pytest.mark.parametrize("seed", SEEDS)
def test_odoo_accepts_the_line_on_the_right_bill(
    odoo: gate.Track1AEnvironment, seed: int
) -> None:
    before, after = _save(odoo, seed, {})
    assert _verify(odoo, before, after) == ("verified", 1.0)
    assert after["other_bills"] == []
    assert {line["invoice_ref"] for line in after["lines"]} == {
        before["bill"]["invoice_ref"]
    }


@pytest.mark.parametrize("mistake", ["line_on_other_bill", "extra_empty_bill"])
@pytest.mark.parametrize("seed", SEEDS)
def test_odoo_rejects_a_change_to_another_bill(
    odoo: gate.Track1AEnvironment, seed: int, mistake: str
) -> None:
    before, after = _save(odoo, seed, {"mistake": mistake})
    assert len(after["other_bills"]) == 1
    assert _verify(odoo, before, after) == ("wrong_effect", 0.0)


@pytest.mark.parametrize("index", range(3))
def test_odoo_rejects_any_line_on_a_missing_bill(
    odoo: gate.Track1AEnvironment, index: int
) -> None:
    before, after = _save(odoo, 0, {})
    after["lines"][index]["invoice_ref"] = "BILL/2026/9999"
    assert _verify(odoo, before, after) == ("wrong_effect", 0.0)


def test_odoo_compares_bills_that_were_already_there(
    odoo: gate.Track1AEnvironment,
) -> None:
    before, after = _save(odoo, 0, {})
    other = {**before["bill"], "invoice_ref": "BILL/2026/0100"}
    before["other_bills"], after["other_bills"] = [other], [copy.deepcopy(other)]
    assert _verify(odoo, before, after) == ("verified", 1.0)

    after["other_bills"][0]["status"] = "posted"
    assert _verify(odoo, before, after) == ("wrong_effect", 0.0)
    after["other_bills"] = []
    assert _verify(odoo, before, after) == ("wrong_effect", 0.0)


def test_odoo_does_not_pass_without_the_other_bills(
    odoo: gate.Track1AEnvironment,
) -> None:
    before, after = _save(odoo, 0, {})
    del after["other_bills"]
    assert _verify(odoo, before, after) == ("reconciliation_required", None)


@pytest.mark.parametrize("name", [ODOO, ERPNEXT])
def test_every_database_connection_is_closed(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows cannot delete the sandbox while a connection is still open."""
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        opened.append(real_connect(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(sqlite3, "connect", connect)
    env, fixture, _ = gate.load_track_1a_env(SUBMISSIONS / name)
    try:
        for action in ({}, *fixture.WRONG_ACTIONS):
            env._target.reset(seed=0)
            env._target.act(action)
            for connection in opened:
                with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                    connection.execute("SELECT 1")
    finally:
        for connection in opened:
            connection.close()
        env.close()
