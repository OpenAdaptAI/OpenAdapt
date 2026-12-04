"""Tests for ``openadapt.auto_compile``: Run 1 with an agent, Run 2..N without."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import openadapt
from openadapt.auto_compile import (
    AutoCompiler,
    AutoRunOutcome,
    CompiledProgram,
    PlaywrightDriver,
    StagedCard,
    _shows,
    auto_compile,
)
from openadapt.transducer_concurrency import LeaseState, SharedWorkLease
from openadapt.wrap_sdk import verify_wrap_receipt

FAST_SETTLE = {"initial_delay_s": 0.0, "max_polls": 2, "sleep": lambda _s: None}
FIELDS = ("#name", "#email", "#member_id")


# ---------------------------------------------------------------------------
# a small app with a form and a list of saved records
# ---------------------------------------------------------------------------


class FakeApp:
    """Shared server state: saved records and how saving misbehaves."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.records: list[dict[str, str]] = []
        self.save_clicks = 0
        self.fields = set(FIELDS)
        self.drop_on_save: str | None = None
        self.error_on_save = False
        self.save_delay_s = 0.0

    def commits_for(self, member_id: str) -> int:
        return sum(1 for r in self.records if r.get("#member_id") == member_id)


class FakeDriver:
    """One browser tab on ``FakeApp``."""

    def __init__(self, app: FakeApp) -> None:
        self.app = app
        self.form: dict[str, str] = {}
        self.screen = "Home"

    def click(self, target: str) -> None:
        if target == "#new":
            self.form = {}
            self.screen = "New member. Name * Email * Member ID * (* required)"
            return
        if target != "#save":
            raise LookupError(f"no element {target}")
        time.sleep(self.app.save_delay_s)
        with self.app.lock:
            self.app.save_clicks += 1
            if self.app.error_on_save:
                self.screen = "Error: could not save member. Try again."
                return
            saved = dict(self.form)
            if self.app.drop_on_save:
                saved.pop(self.app.drop_on_save, None)
            self.app.records.append(saved)
        self.screen = "Member saved. " + " ".join(saved.values())

    def fill(self, target: str, value: str) -> None:
        if target not in self.app.fields:
            raise LookupError(f"no element {target}")
        self.form[target] = value

    def screen_text(self) -> str:
        return self.screen


class ReopeningDriver(FakeDriver):
    def reopen_text(self, params: dict[str, Any]) -> str:
        with self.app.lock:
            for rec in self.app.records:
                if rec.get("#member_id") == params["member_id"]:
                    return "Member record: " + " ".join(rec.values())
        return "No member found"


class StepAgent:
    """A step agent in the ``act(observation, task, history)`` shape. Each
    ``act`` stands for one model call."""

    def __init__(self) -> None:
        self.calls = 0

    def act(self, observation: Any, task: Any, history: list[Any]) -> dict[str, Any]:
        self.calls += 1
        p = task["params"]
        plan = [
            {"type": "click", "target": "#new"},
            {"type": "fill", "target": "#name", "value": p["name"]},
            {"type": "fill", "target": "#email", "value": p["email"]},
            {"type": "fill", "target": "#member_id", "value": p["member_id"]},
            {"type": "submit", "target": "#save"},
            {"type": "done"},
        ]
        return plan[len(history)]


def _params(n: int) -> dict[str, str]:
    return {
        "name": f"Ada Lovelace {n}",
        "email": f"ada{n}@example.org",
        "member_id": f"M-{n:04d}",
    }


@pytest.fixture(autouse=True)
def _local_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    # A lease server set in the shell must not take these runs over.
    monkeypatch.delenv("OPENADAPT_LEASE_URL", raising=False)


@pytest.fixture
def key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@pytest.fixture
def app() -> FakeApp:
    return FakeApp()


def _compiler(
    tmp_path: Path, agent: Any, key: Ed25519PrivateKey, **kw: Any
) -> AutoCompiler:
    return auto_compile(
        agent,
        workflow_id="new-member",
        app="members",
        cache_dir=tmp_path,
        signing_key=key,
        settle_options=FAST_SETTLE,
        lease_poll_s=0.01,
        lease_wait_s=2.0,
        **kw,
    )


def _trusted(receipt: Any, key: Ed25519PrivateKey) -> bool:
    return verify_wrap_receipt(receipt, trusted_keys=[key.public_key()])


def _lease_state(tmp_path: Path, item_key: str) -> Any:
    return SharedWorkLease(tmp_path / "lease.sqlite3").status("members", item_key)


# ---------------------------------------------------------------------------
# Run 1 and Run 2
# ---------------------------------------------------------------------------


def test_run1_calls_agent_compiles_and_verifies(tmp_path, app, key):
    agent = StepAgent()
    compiler = _compiler(tmp_path, agent, key)
    result = compiler.run(FakeDriver(app), _params(1))

    assert result.outcome is AutoRunOutcome.VERIFIED
    assert result.mode == "cold"
    assert result.agent_calls == agent.calls == 6
    assert result.submits == 1 and app.commits_for("M-0001") == 1
    assert result.compiled and result.program_path is not None
    assert _trusted(result.receipt, key)
    assert result.receipt.checked_how == "same_screen"
    assert result.receipt.identity["result"] == "VERIFIED"

    program = compiler.load_program()
    assert program is not None
    fills = [s for s in program.steps if s.op == "fill"]
    assert [(s.target, s.param, s.value) for s in fills] == [
        ("#name", "name", None),
        ("#email", "email", None),
        ("#member_id", "member_id", None),
    ]
    assert program.commit_target == "#save"
    assert program.item_key_fields == ("member_id",)
    # "required" was on the form before the save, so it is not an error marker.
    assert "required" not in program.error_markers
    assert "error" in program.error_markers
    assert _lease_state(tmp_path, "m-0001").state is LeaseState.COMMITTED


def test_run2_replays_with_new_params_and_zero_agent_calls(tmp_path, app, key):
    agent = StepAgent()
    compiler = _compiler(tmp_path, agent, key)
    assert compiler.run(FakeDriver(app), _params(1)).verified
    calls_after_run1 = agent.calls

    result = compiler.run(FakeDriver(app), _params(2))

    assert result.outcome is AutoRunOutcome.VERIFIED
    assert result.mode == "warm"
    assert result.agent_calls == 0 and agent.calls == calls_after_run1
    assert app.records[-1] == {
        "#name": "Ada Lovelace 2",
        "#email": "ada2@example.org",
        "#member_id": "M-0002",
    }
    receipt = result.receipt
    assert _trusted(receipt, key)
    assert receipt.contract_receipt_sha256 == compiler.load_program().sha256
    assert receipt.identity["agent_calls"] == 0
    # A changed receipt or an untrusted key does not verify.
    forged = dict(receipt.to_dict(), reason="edited")
    assert not verify_wrap_receipt(forged, trusted_keys=[key.public_key()])
    other = Ed25519PrivateKey.generate().public_key()
    assert not verify_wrap_receipt(receipt, trusted_keys=[other])


def test_plain_callable_agent_counts_one_call(tmp_path, app, key):
    seen: list[int] = []

    def script(driver: Any, params: dict[str, str]) -> None:
        seen.append(1)
        driver.click("#new")
        for name in ("name", "email", "member_id"):
            driver.fill(f"#{name}", params[name])
        driver.submit("#save")

    compiler = _compiler(tmp_path, script, key)
    first = compiler.run(FakeDriver(app), _params(1))
    second = compiler.run(FakeDriver(app), _params(2))
    assert (first.agent_calls, second.agent_calls, len(seen)) == (1, 0, 1)
    assert first.verified and second.verified


def test_reopened_record_is_checked_when_the_driver_can_reopen(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)
    first = compiler.run(ReopeningDriver(app), _params(1))
    second = compiler.run(ReopeningDriver(app), _params(2))
    assert first.verified and second.verified
    assert second.receipt.checked_how == "reopened"
    # The program needs a reopen; a driver without one stops before acting.
    third = compiler.run(FakeDriver(app), _params(3))
    assert third.outcome is AutoRunOutcome.STOPPED
    assert app.commits_for("M-0003") == 0


# ---------------------------------------------------------------------------
# exactly once
# ---------------------------------------------------------------------------


def test_same_item_again_is_skipped(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)
    compiler.run(FakeDriver(app), _params(1))
    assert compiler.run(FakeDriver(app), _params(2)).verified

    again = compiler.run(FakeDriver(app), _params(2))

    assert again.outcome is AutoRunOutcome.DUPLICATE_SKIPPED
    assert again.submits == 0
    assert app.commits_for("M-0002") == 1
    assert not again.receipt.dispatched
    assert _trusted(again.receipt, key)


def test_two_threads_racing_on_one_item_save_it_once(tmp_path, app, key):
    agent = StepAgent()
    _compiler(tmp_path, agent, key).run(FakeDriver(app), _params(1))
    app.save_delay_s = 0.05
    barrier = threading.Barrier(2)
    results: list[Any] = []

    def worker() -> None:
        compiler = _compiler(tmp_path, agent, key)
        barrier.wait()
        results.append(compiler.run(FakeDriver(app), _params(7)))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert sorted(r.outcome.value for r in results) == [
        "DUPLICATE_SKIPPED",
        "VERIFIED",
    ], [r.reason for r in results]
    assert app.commits_for("M-0007") == 1
    assert sum(r.submits for r in results) == 1
    assert sum(r.agent_calls for r in results) == 0
    assert _lease_state(tmp_path, "m-0007").state is LeaseState.COMMITTED


# ---------------------------------------------------------------------------
# drift and failed checks stop
# ---------------------------------------------------------------------------


def test_missing_field_stops_before_the_save(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)
    compiler.run(FakeDriver(app), _params(1))
    app.fields.discard("#email")

    result = compiler.run(FakeDriver(app), _params(3))

    assert result.outcome is AutoRunOutcome.STOPPED
    assert "#email" in result.reason and result.submits == 0
    assert app.save_clicks == 1 and app.commits_for("M-0003") == 0
    assert result.receipt.outcome == "blocked" and not result.receipt.verified
    # Nothing was sent, so the item is free again once the field is back.
    assert _lease_state(tmp_path, "m-0003").state is LeaseState.RELEASED
    app.fields.add("#email")
    assert compiler.run(FakeDriver(app), _params(3)).verified
    assert app.commits_for("M-0003") == 1


def test_value_missing_after_save_stops_and_blocks_retry(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)
    compiler.run(FakeDriver(app), _params(1))
    app.drop_on_save = "#email"

    result = compiler.run(FakeDriver(app), _params(4))

    assert result.outcome is AutoRunOutcome.STOPPED
    assert result.submits == 1
    assert "post_save_screen:#email" in result.reason
    assert result.receipt.outcome == "refuted" and not result.receipt.verified
    assert result.receipt.checked_how == "same_screen"
    record = _lease_state(tmp_path, "m-0004")
    assert record.state is LeaseState.PENDING and record.uncertain
    # A retry must not save again while the first save is unexplained.
    app.drop_on_save = None
    retry = compiler.run(FakeDriver(app), _params(4))
    assert retry.outcome is AutoRunOutcome.STOPPED and retry.submits == 0
    assert app.commits_for("M-0004") == 1


def test_error_text_after_save_stops(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)
    compiler.run(FakeDriver(app), _params(1))
    app.error_on_save = True

    result = compiler.run(FakeDriver(app), _params(5))

    assert result.outcome is AutoRunOutcome.STOPPED
    assert "error_text" in result.reason
    assert not result.receipt.verified


def test_run1_failed_check_compiles_nothing(tmp_path, app, key):
    app.drop_on_save = "#name"
    compiler = _compiler(tmp_path, StepAgent(), key)

    result = compiler.run(FakeDriver(app), _params(1))

    assert result.outcome is AutoRunOutcome.STOPPED
    assert not result.compiled and compiler.load_program() is None


def test_params_that_dont_match_the_program_stop(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)
    compiler.run(FakeDriver(app), _params(1))
    driver = FakeDriver(app)

    result = compiler.run(driver, {"name": "Grace", "member_id": "M-0009"})

    assert result.outcome is AutoRunOutcome.STOPPED
    assert driver.screen == "Home" and app.save_clicks == 1


def test_changed_program_file_stops(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)
    compiler.run(FakeDriver(app), _params(1))
    raw = json.loads(compiler.program_path.read_text())
    raw["commit_target"] = "#delete"
    compiler.program_path.write_text(json.dumps(raw))

    result = compiler.run(FakeDriver(app), _params(2))

    assert result.outcome is AutoRunOutcome.STOPPED
    assert "changed" in result.reason and app.save_clicks == 1


# ---------------------------------------------------------------------------
# the save card hook
# ---------------------------------------------------------------------------


def test_refused_save_card_sends_nothing(tmp_path, app, key):
    cards: list[StagedCard] = []

    def refuse(card: StagedCard) -> bool:
        cards.append(card)
        return False

    compiler = _compiler(tmp_path, StepAgent(), key, on_before_commit=refuse)
    result = compiler.run(FakeDriver(app), _params(1))

    assert result.outcome is AutoRunOutcome.STOPPED
    assert result.submits == 0 and app.save_clicks == 0 and app.records == []
    assert not result.compiled and compiler.load_program() is None
    assert cards[0].fields == {
        "#name": "Ada Lovelace 1",
        "#email": "ada1@example.org",
        "#member_id": "M-0001",
    }
    assert cards[0].commit_target == "#save"
    assert _lease_state(tmp_path, "m-0001").state is LeaseState.RELEASED


def test_approved_save_card_saves(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key, on_before_commit=lambda c: True)
    assert compiler.run(FakeDriver(app), _params(1)).verified
    assert app.save_clicks == 1


def test_fills_are_never_gated(tmp_path, app, key):
    """The hook runs once, at the save, not on each field."""
    seen: list[int] = []
    compiler = _compiler(
        tmp_path, StepAgent(), key, on_before_commit=lambda c: seen.append(1) or True
    )
    assert compiler.run(FakeDriver(app), _params(1)).verified
    assert seen == [1]


# ---------------------------------------------------------------------------
# compile and match rules
# ---------------------------------------------------------------------------


def test_value_matching_two_params_is_not_compiled(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)
    params = {"name": "Same", "email": "Same", "member_id": "M-0001"}

    result = compiler.run(FakeDriver(app), params)

    assert result.verified and not result.compiled
    assert "several parameters" in result.reason
    assert compiler.load_program() is None


def test_matching_is_whole_word_and_never_empty():
    assert _shows("M-0001", "Member saved. m-0001")
    assert not _shows("1", "ID 12")
    assert not _shows("", "anything")
    assert not _shows("   ", "anything")


def test_program_round_trip():
    program = CompiledProgram(
        workflow_id="w",
        app="a",
        steps=(),
        commit_target="#save",
        params=("x",),
        item_key_fields=("x",),
        error_markers=("error",),
        check_reopened=False,
        source_trace_sha256="0" * 64,
    )
    assert CompiledProgram.from_json(program.to_json()) == program


def test_playwright_driver_calls_the_page():
    calls: list[tuple[Any, ...]] = []

    class Page:
        def goto(self, url):
            calls.append(("goto", url))

        def fill(self, sel, value, timeout):
            calls.append(("fill", sel, value, timeout))

        def click(self, sel, timeout):
            calls.append(("click", sel, timeout))

        def inner_text(self, sel):
            return "body text"

    driver = PlaywrightDriver(Page(), timeout_ms=100)
    driver.goto("http://localhost/new")
    driver.fill("#a", "b")
    driver.click("#save")
    assert driver.screen_text() == "body text"
    assert calls == [
        ("goto", "http://localhost/new"),
        ("fill", "#a", "b", 100),
        ("click", "#save", 100),
    ]


def test_exported_from_openadapt():
    assert openadapt.AutoCompiler is AutoCompiler
    assert openadapt.AutoRunOutcome is AutoRunOutcome


def test_refuted_screen_never_frees_the_record_for_a_retry(tmp_path, app, key):
    """Even with ``absent_is_final``, a save whose screen check failed keeps
    the record held: a refuted screen is not proof the record is absent."""
    compiler = _compiler(tmp_path, StepAgent(), key)
    compiler.settle_options = {**FAST_SETTLE, "absent_is_final": True}
    compiler.run(FakeDriver(app), _params(1))
    app.drop_on_save = "#email"
    assert compiler.run(FakeDriver(app), _params(6)).outcome is AutoRunOutcome.STOPPED
    app.drop_on_save = None
    retry = compiler.run(FakeDriver(app), _params(6))
    assert retry.outcome is AutoRunOutcome.STOPPED and retry.submits == 0
    assert app.commits_for("M-0006") == 1
