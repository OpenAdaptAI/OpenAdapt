"""Tests for ``openadapt.auto_compile``: Run 1 with an agent, Run 2..N without."""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import openadapt
from openadapt.auto_compile import (
    DEFAULT_ERROR_MARKERS,
    AutoCompiler,
    AutoRunOutcome,
    CommitRejected,
    CompiledProgram,
    PlaywrightDriver,
    StagedCard,
    _Recorder,
    _shows,
    auto_compile,
    mask_dom_for_repair,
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
        self.unsaved_fields: set[str] = {"#nickname"}
        self.drop_on_save: str | None = None
        #: Selectors renamed since Run 1, mapped back to the field they are:
        #: the reopened record is read by field, as ``reopen_fields`` does.
        self.renamed: dict[str, str] = {}
        self.error_on_save = False
        self.save_delay_s = 0.0

    def commits_for(self, member_id: str) -> int:
        return sum(1 for r in self.records if r.get("#member_id") == member_id)


class ScreenOnlyDriver:
    """One browser tab on ``FakeApp`` that can't reopen a saved record.

    Like a real optimistic app, the success banner repeats what was typed,
    not what the store kept.
    """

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
            saved = {
                k: v for k, v in self.form.items() if k not in self.app.unsaved_fields
            }
            if self.app.drop_on_save:
                saved.pop(self.app.drop_on_save, None)
            self.app.records.append(saved)
        self.screen = "Member saved. " + " ".join(self.form.values())

    def fill(self, target: str, value: str) -> None:
        if target not in self.app.fields | self.app.unsaved_fields:
            raise LookupError(f"no element {target}")
        self.form[target] = value

    def screen_text(self) -> str:
        return self.screen

    def is_submit_control(self, target: str) -> bool:
        """The page's answer to "does a click here submit the form?"."""
        return target == "#save"


class FakeDriver(ScreenOnlyDriver):
    """A tab that can also reopen a saved record and read the page HTML."""

    def dom(self) -> str:
        inputs = "".join(
            f'<label>{t[1:]} <input id="{t[1:]}" value="{self.form.get(t, "")}">'
            "</label>"
            for t in sorted(self.app.fields | self.app.unsaved_fields)
        )
        return (
            f'<form>{inputs}<button id="save">Save</button></form><p>{self.screen}</p>'
        )

    def reopen_text(self, params: dict[str, Any]) -> dict[str, str]:
        """Each field's stored value, read from the reopened record."""
        with self.app.lock:
            for rec in self.app.records:
                if rec.get("#member_id") == params["member_id"]:
                    return {self.app.renamed.get(k, k): v for k, v in rec.items()}
        return {}


class ScriptSaveDriver(FakeDriver):
    """A page whose save button saves from a script: the probe can't see it."""

    def is_submit_control(self, target: str) -> bool:
        return False


ReopeningDriver = FakeDriver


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
    # "#new" opens a blank form; it never saves.
    kw.setdefault("safe_clicks", ("#new",))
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
    assert result.receipt.checked_how == "reopened"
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
    # Every error word is kept. "required" on the form before the save is
    # judged against each run's own screen, not dropped for good.
    assert {"required", "error"} <= set(program.error_markers)
    assert program.reopened_error_lines == {}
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
    driver = ScreenOnlyDriver(app)
    third = compiler.run(driver, _params(3))
    assert third.outcome is AutoRunOutcome.STOPPED
    assert "can't reopen" in third.reason and driver.screen == "Home"
    assert app.commits_for("M-0003") == 0


def test_driver_that_cant_reopen_stops_before_typing(tmp_path, app, key):
    agent = StepAgent()
    driver = ScreenOnlyDriver(app)
    result = _compiler(tmp_path, agent, key).run(driver, _params(1))

    assert result.outcome is AutoRunOutcome.STOPPED
    assert "require_reopen=False" in result.reason
    assert agent.calls == 0 and result.submits == 0 and app.save_clicks == 0
    assert driver.screen == "Home" and result.receipt.outcome == "blocked"


def test_require_reopen_false_checks_the_screen_and_says_so(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key, require_reopen=False)
    first = compiler.run(ScreenOnlyDriver(app), _params(1))
    second = compiler.run(ScreenOnlyDriver(app), _params(2))
    assert first.verified and second.verified
    assert first.receipt.checked_how == second.receipt.checked_how == "same_screen"
    assert not compiler.load_program().check_reopened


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
    """The banner says "saved" and shows every typed value; the stored record
    dropped the email. Only the reopened record shows it."""
    compiler = _compiler(tmp_path, StepAgent(), key)
    compiler.run(FakeDriver(app), _params(1))
    app.drop_on_save = "#email"
    driver = FakeDriver(app)

    result = compiler.run(driver, _params(4))

    assert "saved" in driver.screen.lower()
    assert all(v in driver.screen for v in _params(4).values())
    assert app.records[-1] == {"#name": "Ada Lovelace 4", "#member_id": "M-0004"}
    assert result.outcome is AutoRunOutcome.STOPPED
    assert result.submits == 1
    assert "reopened:#email" in result.reason
    assert "post_save_screen:#email" not in result.reason
    # The reopened record has no email field to read: not shown, so uncertain.
    assert result.receipt.outcome == "uncertain" and not result.receipt.verified
    assert result.receipt.checked_how == "unchecked"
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


def test_run1_partial_save_behind_a_full_banner_stops_and_compiles_nothing(
    tmp_path, app, key
):
    """Grok's case on Run 1: banner shows every typed value and "saved", the
    reopened record lacks one. Never VERIFIED, never compiled, lease held."""
    app.drop_on_save = "#name"
    compiler = _compiler(tmp_path, StepAgent(), key)
    driver = FakeDriver(app)

    result = compiler.run(driver, _params(1))

    assert driver.screen == "Member saved. Ada Lovelace 1 ada1@example.org M-0001"
    assert result.outcome is AutoRunOutcome.STOPPED and not result.verified
    assert result.submits == 1 and "reopened:#name" in result.reason
    assert not result.compiled and compiler.load_program() is None
    assert result.receipt.outcome == "uncertain" and not result.receipt.verified
    record = _lease_state(tmp_path, "m-0001")
    assert record.state is LeaseState.PENDING and record.uncertain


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

        def click(self, sel, timeout, strict):
            # strict: a selector that matches several elements raises.
            calls.append(("click", sel, timeout, strict))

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
        ("click", "#save", 100, True),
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


# ---------------------------------------------------------------------------
# clicks that save go through the held save
# ---------------------------------------------------------------------------


class _Page:
    """A stand-in Playwright page whose ``#save`` button submits its form."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def click(self, sel: str, timeout: float) -> None:
        self.calls.append(("click", sel))

    def locator(self, sel: str) -> Any:
        page = self

        class Handle:
            def evaluate(self, _js: str) -> bool:
                page.calls.append(("probe", sel))
                return sel == "#save"

            def click(self, timeout: float) -> None:
                page.calls.append(("click", sel))

        class Locator:
            def count(self) -> int:
                return 1

            def element_handle(self, timeout: float) -> Handle:
                return Handle()

        return Locator()


def test_recorder_has_no_raw_page():
    driver = PlaywrightDriver(_Page())
    recorder = _Recorder(driver, lambda _t: None)
    with pytest.raises(AttributeError, match="has no 'page'"):
        recorder.page  # noqa: B018
    with pytest.raises(AttributeError):
        recorder.timeout_ms  # noqa: B018


def test_agent_reaching_for_the_raw_page_saves_nothing(tmp_path, app, key):
    def script(driver: Any, params: dict[str, str]) -> None:
        driver.click("#new")
        driver.fill("#name", params["name"])
        driver.page.click("#save")  # the bypass Grok described

    result = _compiler(tmp_path, script, key).run(FakeDriver(app), _params(1))

    assert result.outcome is AutoRunOutcome.STOPPED
    assert "AttributeError" in result.reason
    assert result.submits == 0 and app.save_clicks == 0
    assert _lease_state(tmp_path, "m-0001").state is LeaseState.RELEASED


def _clicking_script(driver: Any, params: dict[str, str]) -> None:
    """A plain Playwright-style script: it clicks the save button itself."""
    driver.click("#new")
    for name in ("name", "email", "member_id"):
        driver.fill(f"#{name}", params[name])
    driver.click("#save")


def test_click_on_save_is_held_and_refusal_sends_nothing(tmp_path, app, key):
    cards: list[StagedCard] = []
    compiler = _compiler(
        tmp_path,
        _clicking_script,
        key,
        commit_targets=("#save",),
        on_before_commit=lambda card: cards.append(card) and False,
    )

    result = compiler.run(FakeDriver(app), _params(1))

    assert result.outcome is AutoRunOutcome.STOPPED
    assert len(cards) == 1 and cards[0].commit_target == "#save"
    assert result.submits == 0 and app.save_clicks == 0 and app.records == []
    assert compiler.load_program() is None
    assert _lease_state(tmp_path, "m-0001").state is LeaseState.RELEASED


def test_click_on_save_accepted_saves_once_and_replays_once(tmp_path, app, key):
    seen: list[str] = []
    compiler = _compiler(
        tmp_path,
        _clicking_script,
        key,
        commit_targets=("#save",),
        on_before_commit=lambda card: seen.append(card.commit_target) or True,
    )

    first = compiler.run(FakeDriver(app), _params(1))
    assert first.verified and first.compiled, first.reason
    assert seen == ["#save"]
    assert first.submits == 1 and app.save_clicks == 1
    assert first.settle is not None and first.settle.lease_committed
    program = compiler.load_program()
    assert program.commit_target == "#save"
    assert ("click", "#save") not in [(s.op, s.target) for s in program.steps]

    second = compiler.run(FakeDriver(app), _params(2))
    assert second.verified and second.mode == "warm"
    assert second.submits == 1 and app.save_clicks == 2
    assert app.commits_for("M-0002") == 1


def test_step_agent_click_on_save_is_held(tmp_path, app, key):
    class ClickAgent(StepAgent):
        def act(self, observation, task, history):
            action = super().act(observation, task, history)
            if action["type"] == "submit":
                return {"type": "click", "target": "#save"}
            return action

    refused = _compiler(
        tmp_path / "a",
        ClickAgent(),
        key,
        commit_targets=("#save",),
        on_before_commit=lambda c: False,
    ).run(FakeDriver(app), _params(1))
    assert refused.outcome is AutoRunOutcome.STOPPED and app.save_clicks == 0

    accepted = _compiler(
        tmp_path / "b", ClickAgent(), key, commit_targets=("#save",)
    ).run(FakeDriver(app), _params(1))
    assert accepted.verified and accepted.submits == 1 and app.save_clicks == 1


def test_undeclared_click_after_typing_is_refused(tmp_path, app, key):
    """With no commit_targets, a click after typing might save; it is not sent."""
    result = _compiler(tmp_path, _clicking_script, key).run(
        ScriptSaveDriver(app), _params(1)
    )

    assert result.outcome is AutoRunOutcome.STOPPED
    assert "commit_targets" in result.reason and "nothing was sent" in result.reason
    assert result.submits == 0 and app.save_clicks == 0
    assert _lease_state(tmp_path, "m-0001").state is LeaseState.RELEASED


def test_safe_click_after_typing_is_recorded(tmp_path, app, key):
    def script(driver: Any, params: dict[str, str]) -> None:
        driver.click("#new")
        driver.fill("#name", params["name"])
        driver.click("#new")  # say, "next page"; declared as never saving
        for name in ("name", "email", "member_id"):
            driver.fill(f"#{name}", params[name])
        driver.submit("#save")

    compiler = _compiler(tmp_path, script, key, safe_clicks=("#new",))
    assert compiler.run(FakeDriver(app), _params(1)).verified
    assert [s.op for s in compiler.load_program().steps].count("click") == 2


def test_save_clicked_as_a_step_and_submitted_is_not_compiled(tmp_path, app, key):
    def script(driver: Any, params: dict[str, str]) -> None:
        driver.click("#new")
        for name in ("name", "email", "member_id"):
            driver.fill(f"#{name}", params[name])
        driver.click("#save")
        driver.submit("#save")

    compiler = _compiler(tmp_path, script, key, safe_clicks=("#new", "#save"))
    result = compiler.run(ScriptSaveDriver(app), _params(1))
    # The misdeclared click saved once; the held save is not sent again, and
    # the record stays held for a person instead of being freed for a retry.
    assert result.outcome is AutoRunOutcome.STOPPED and app.save_clicks == 1
    assert result.submits == 1 and result.receipt.outcome == "uncertain"
    assert not result.compiled and compiler.load_program() is None
    record = _lease_state(tmp_path, "m-0001")
    assert record.state is LeaseState.PENDING and record.uncertain


def test_playwright_driver_reports_submit_controls(tmp_path, app, key):
    page = _Page()
    driver = PlaywrightDriver(page)
    recorder = _Recorder(driver, lambda t: page.calls.append(("held", t)))
    recorder.click("#save")
    assert page.calls == [("probe", "#save"), ("held", "#save")]
    page.calls.clear()
    # Not a submit control, but not declared safe either: a script on the
    # page could save from it, so it is refused even before anything is typed.
    with pytest.raises(CommitRejected, match="safe_clicks"):
        recorder.click("#menu")
    assert page.calls == [("probe", "#menu")]
    safe = _Recorder(driver, lambda t: None, safe_clicks=("#menu",))
    page.calls.clear()
    assert safe.click("#menu") is None
    # A listed click is still probed before it is sent, and asked again on
    # the very element that is clicked.
    assert page.calls == [("probe", "#menu"), ("probe", "#menu"), ("click", "#menu")]


def test_commit_and_safe_lists_must_not_overlap(tmp_path, key):
    with pytest.raises(ValueError):
        _compiler(
            tmp_path, StepAgent(), key, commit_targets=("#a",), safe_clicks=("#a",)
        )
    with pytest.raises(TypeError):
        _compiler(tmp_path, StepAgent(), key, commit_targets="#save")


# ---------------------------------------------------------------------------
# reopening with a real driver
# ---------------------------------------------------------------------------


def test_playwright_driver_reopens_in_a_new_tab():
    opened: list[Any] = []

    class Tab:
        def goto(self, url, timeout):
            opened.append(("goto", url))

        def inner_text(self, sel, timeout):
            return "Member record Ada"

        def close(self):
            opened.append("closed")

    class Context:
        def new_page(self):
            return Tab()

    class Page:
        context = Context()

    driver = PlaywrightDriver(Page(), reopen_url="https://h/members/{member_id}")
    assert driver.can_reopen
    assert driver.reopen_text({"member_id": "M 1/2"}) == "Member record Ada"
    assert opened == [("goto", "https://h/members/M%201%2F2"), "closed"]
    assert not PlaywrightDriver(Page()).can_reopen
    assert PlaywrightDriver(Page(), reopen_fn=lambda p: "x").reopen_text({}) == "x"


# ---------------------------------------------------------------------------
# drift repair sees only a masked page
# ---------------------------------------------------------------------------


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.lower()))


def test_mask_dom_hides_every_value_in_every_form():
    page = (
        '<input value="Ada Lovelace"><a href="/m?e=ada%40example.org">'
        "ADA LOVELACE</a><p>Tom &amp; Jerry</p><i>M-0001</i>"
    )
    values = ["Ada Lovelace", "ada@example.org", "Tom & Jerry", "M-0001", "0", ""]
    masked, tokens = mask_dom_for_repair(page, values)
    for raw in ("ada", "lovelace", "example", "tom", "jerry", "m", "0001", "0"):
        assert raw not in _words(masked), (raw, masked)
    assert "%40" not in masked
    # Prefilled values, links and page text are dropped; only the control stays.
    assert masked == '<input data-oa-control="c1">' and tokens == {}
    labelled, tokens = mask_dom_for_repair(
        '<label>Ada Lovelace</label><input id="M-0001">', values
    )
    assert "ada" not in _words(labelled) and "0001" not in _words(labelled)
    # The placeholders map back to the page's words and stay on this computer.
    assert {"Ada", "Lovelace", "0001"} <= set(tokens.values())
    assert all(re.fullmatch(r"SYM_[0-9A-F]{8}", t) for t in tokens)


def test_mask_dom_hides_other_records_and_keeps_form_words():
    page = (
        "<table><tr><td>Grace Hopper</td><td>1906-12-09</td><td>Active</td></tr>"
        '</table><script>var patient = "Alan Turing";</script><!-- MRN 42 -->'
        '<label for="email">Email</label><input id="email" name="email">'
        '<button id="save" type="submit">Save</button>'
    )
    masked, _tokens = mask_dom_for_repair(
        page, ["Ada"], trusted_words=["email", "save", "submit"]
    )
    for raw in ("grace", "hopper", "1906", "12", "09", "active", "alan", "turing"):
        assert raw not in _words(masked), (raw, masked)
    assert "MRN" not in masked and "<script" not in masked
    assert 'id="email"' in masked and ">Save</button>" in masked
    assert 'type="submit"' in masked and "<td" not in masked
    # Without caller-supplied trusted_words, even "Email" and "Phone" are masked.
    default_masked, _ = mask_dom_for_repair(
        '<label>Phone</label><input aria-label="Email">', []
    )
    assert "phone" not in _words(default_masked) and "email" not in _words(
        default_masked
    )


def test_mask_dom_masks_a_form_word_that_is_a_typed_value():
    masked, _ = mask_dom_for_repair(
        '<label>Name: New</label><input id="name">',
        ["New"],
        trusted_words=["name", "new"],
    )
    assert "new" not in _words(masked) and 'id="name"' in masked


def test_mask_dom_refuses_a_value_it_cant_hide():
    # Captions mask every non-word run (including hyphens and symbols); only
    # hyphens inside id/name/for stay as separators, and mask.check catches any
    # raw value that survives.
    masked, tokens = mask_dom_for_repair("<label>#!# --- Yes</label>", ["#!#"])
    assert "#!#" not in masked and "---" not in masked and "Yes" not in masked
    assert {"#!#", "---", "Yes"} <= set(tokens.values())
    with pytest.raises(ValueError):
        mask_dom_for_repair('<input id="---">', ["---"])


class _Repair:
    def __init__(self, answer: str | None) -> None:
        self.answer = answer
        self.seen: list[tuple[str, str]] = []

    def __call__(self, twin: str, failed: str) -> str | None:
        self.seen.append((twin, failed))
        return self.answer


def _drift(tmp_path, app, key, repair, *, repair_labels=("email",)):
    compiler = _compiler(
        tmp_path,
        StepAgent(),
        key,
        on_drift_repair=repair,
        repair_labels=repair_labels,
    )
    assert compiler.run(FakeDriver(app), _params(1)).verified
    app.fields = (app.fields - {"#email"}) | {"#email_address"}
    app.renamed = {"#email_address": "#email"}
    return compiler


def test_drift_repair_sees_no_typed_value(tmp_path, app, key):
    repair = _Repair("#email_address")
    compiler = _drift(
        tmp_path, app, key, repair, repair_labels=("name", "email", "save")
    )

    compiler.run(FakeDriver(app), _params(3))

    assert len(repair.seen) == 1
    twin, failed = repair.seen[0]
    assert failed == "#email"
    for value in _params(3).values():
        assert value.lower() not in twin.lower()
        for word in re.findall(r"\w+", value.lower()):
            assert word not in _words(twin), (word, twin)
    # The name was typed into the page before the email step failed; the
    # form words and structure stay readable.
    assert 'id="name"' in twin and 'id="email"' not in twin
    assert "value=" not in twin  # what the page holds is never shown
    assert '<button id="save" data-oa-control="c5">Save</button>' in twin


def test_drift_repair_that_verifies_updates_the_program(tmp_path, app, key):
    repair = _Repair("#email_address")
    compiler = _drift(tmp_path, app, key, repair)
    before = compiler.load_program().sha256

    healed = compiler.run(FakeDriver(app), _params(3))

    assert healed.outcome is AutoRunOutcome.VERIFIED, healed.reason
    assert healed.repaired == (("#email", "#email_address"),)
    assert healed.agent_calls == 0 and healed.submits == 1
    assert "program updated" in healed.reason
    program = compiler.load_program()
    assert program.sha256 != before and program.sha256 == healed.program_sha256
    assert "#email_address" in [s.target for s in program.steps]
    assert healed.receipt.contract_receipt_sha256 == program.sha256
    # The next run replays the repaired program without asking again.
    nxt = compiler.run(FakeDriver(app), _params(4))
    assert nxt.verified and not nxt.repaired and len(repair.seen) == 1


def test_drift_repair_that_fails_verification_keeps_the_program(tmp_path, app, key):
    """The proposed field exists but isn't stored: the reopened record lacks
    the email, the run stops, and the cached program is unchanged."""
    repair = _Repair("#nickname")
    compiler = _drift(tmp_path, app, key, repair)
    before = compiler.program_path.read_bytes()

    result = compiler.run(FakeDriver(app), _params(3))

    assert result.outcome is AutoRunOutcome.STOPPED
    assert result.submits == 1 and "reopened:#email" in result.reason
    assert not result.repaired
    assert app.records[-1] == {"#name": "Ada Lovelace 3", "#member_id": "M-0003"}
    assert compiler.program_path.read_bytes() == before
    record = _lease_state(tmp_path, "m-0003")
    assert record.state is LeaseState.PENDING and record.uncertain


def test_drift_repair_with_a_missing_selector_stops_before_the_save(tmp_path, app, key):
    compiler = _drift(tmp_path, app, key, _Repair("#nope"))
    before = compiler.program_path.read_bytes()

    result = compiler.run(FakeDriver(app), _params(3))

    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "repair #nope failed too" in result.reason
    assert app.save_clicks == 1 and compiler.program_path.read_bytes() == before
    assert _lease_state(tmp_path, "m-0003").state is LeaseState.RELEASED


@pytest.mark.parametrize("answer", [None, "#email", "#{{FIELD_0}}", "#name"])
def test_drift_repair_declined_or_unsafe_stops(tmp_path, app, key, answer):
    compiler = _drift(tmp_path, app, key, _Repair(answer))
    before = compiler.program_path.read_bytes()

    result = compiler.run(FakeDriver(app), _params(3))

    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert app.save_clicks == 1 and compiler.program_path.read_bytes() == before


# ---------------------------------------------------------------------------
# openadapt.wrap(..., auto_compile=...)
# ---------------------------------------------------------------------------


def test_wrap_with_auto_compile_builds_the_compiler(tmp_path, app, key):
    agent = StepAgent()
    compiler = openadapt.wrap(
        agent,
        auto_compile={
            "workflow_id": "new-member",
            "app": "members",
            "cache_dir": tmp_path,
            "settle_options": FAST_SETTLE,
            "safe_clicks": ("#new",),
        },
        signing_key=key,
    )
    assert isinstance(compiler, AutoCompiler) and compiler.signing_key is key
    assert compiler.run(FakeDriver(app), _params(1)).verified
    assert compiler.run(FakeDriver(app), _params(2)).agent_calls == 0

    by_id = openadapt.wrap(agent, auto_compile="new-member")
    assert isinstance(by_id, AutoCompiler) and by_id.workflow_id == "new-member"
    decorated = openadapt.wrap(auto_compile="w")(agent)
    assert isinstance(decorated, AutoCompiler) and decorated.agent is agent


def test_wrap_with_auto_compile_rejects_options_that_dont_apply():
    with pytest.raises(TypeError, match="check"):
        openadapt.wrap(StepAgent(), auto_compile="w", check=lambda *a: True)
    with pytest.raises(TypeError, match="workflow_id"):
        openadapt.wrap(StepAgent(), auto_compile={"app": "x"})


# ---------------------------------------------------------------------------
# review findings on ee8e2d02 (Codex), one test each
# ---------------------------------------------------------------------------


class GotoDriver(FakeDriver):
    """A tab that can also open an address; ``goto`` returns a live object."""

    def __init__(self, app: FakeApp) -> None:
        super().__init__(app)
        self.opened: list[str] = []

    def goto(self, url: str) -> Any:
        self.opened.append(url)
        self.click("#new")
        return self  # stands in for a Playwright response holding the page


def test_recorder_returns_nothing_a_page_can_be_reached_through(app):
    recorder = _Recorder(GotoDriver(app), lambda _t: None, safe_clicks=("#new",))
    assert recorder.goto("https://crm.example/new") is None
    assert recorder.fill("#name", "Ada") is None
    assert recorder.click("#new") is None


def test_unlisted_click_on_a_prefilled_form_is_refused(tmp_path, app, key):
    """Nothing typed yet, but the form may be prefilled and a script on the
    page may save from any element: an unlisted click is never sent."""

    def script(driver: Any, params: dict[str, str]) -> None:
        driver.click("#save")  # a JavaScript save the probe can't see

    result = _compiler(tmp_path, script, key, safe_clicks=()).run(
        ScriptSaveDriver(app), _params(1)
    )
    assert result.outcome is AutoRunOutcome.STOPPED and app.save_clicks == 0
    assert result.submits == 0 and "safe_clicks" in result.reason
    assert _lease_state(tmp_path, "m-0001").state is LeaseState.RELEASED


class ProbingDriver(FakeDriver):
    """A tab whose page says which elements submit their form."""

    submits: frozenset[str] = frozenset({"#save"})

    def is_submit_control(self, target: str) -> bool:
        return target in self.submits


def test_replayed_click_that_now_saves_is_not_sent(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)
    assert compiler.run(ProbingDriver(app), _params(1)).compiled
    driver = ProbingDriver(app)
    driver.submits = frozenset({"#save", "#new"})  # "#new" now saves the form

    result = compiler.run(driver, _params(2))

    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "now submits its form" in result.reason
    assert app.save_clicks == 1  # only Run 1's save
    assert _lease_state(tmp_path, "m-0002").state is LeaseState.RELEASED


def test_drift_repair_never_repairs_a_click(tmp_path, app, key):
    repair = _Repair("#save")
    compiler = _compiler(
        tmp_path,
        StepAgent(),
        key,
        on_drift_repair=repair,
        repair_labels=("email",),
    )
    assert compiler.run(FakeDriver(app), _params(1)).compiled

    class Renamed(FakeDriver):
        def click(self, target: str) -> None:
            if target == "#new":
                raise LookupError("no element #new")
            super().click(target)

    result = compiler.run(Renamed(app), _params(2))
    assert result.outcome is AutoRunOutcome.STOPPED and repair.seen == []
    assert app.save_clicks == 1


@pytest.mark.parametrize("answer", ["#save", "#commit"])
def test_drift_repair_never_proposes_a_save_control(tmp_path, app, key, answer):
    repair = _Repair(answer)
    compiler = _compiler(
        tmp_path, StepAgent(), key, on_drift_repair=repair, commit_targets=("#commit",)
    )
    assert compiler.run(FakeDriver(app), _params(1)).compiled
    app.fields = (app.fields - {"#email"}) | {"#email_address"}

    result = compiler.run(FakeDriver(app), _params(2))

    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "save control" in result.reason
    assert app.save_clicks == 1 and len(app.records) == 1


def test_dropped_field_inside_the_record_id_is_not_verified(tmp_path, app, key):
    """The store keeps the ID ``LOT-ALPHA-101`` but drops the name ``ALPHA``."""
    params = {"name": "ALPHA", "email": "lot@example.org", "member_id": "LOT-ALPHA-101"}
    app.drop_on_save = "#name"
    compiler = _compiler(tmp_path, StepAgent(), key)

    result = compiler.run(FakeDriver(app), params)

    assert result.outcome is AutoRunOutcome.STOPPED, result.reason
    assert "reopened:#name" in result.reason
    assert not result.compiled and compiler.load_program() is None
    record = _lease_state(tmp_path, "lot-alpha-101")
    assert record.state is LeaseState.PENDING and record.uncertain


def test_value_inside_a_longer_value_is_not_its_own_showing():
    from openadapt.auto_compile import _own_showings

    assert _own_showings("ALPHA", "Record LOT-ALPHA-101", ["LOT-ALPHA-101"]) == 0
    assert _own_showings("ALPHA", "ALPHA LOT-ALPHA-101", ["LOT-ALPHA-101"]) == 1
    assert _own_showings("1", "Ada Lovelace 1", ["Ada Lovelace 1"]) == 0


def test_reopen_that_returns_each_field_is_judged_field_by_field(tmp_path, app, key):
    class FieldDriver(FakeDriver):
        def reopen_text(self, params: dict[str, Any]) -> Any:
            for rec in self.app.records:
                if rec.get("#member_id") == params["member_id"]:
                    return dict(rec)
            return {}

    app.drop_on_save = "#name"
    params = {"name": "ALPHA", "email": "lot@example.org", "member_id": "LOT-ALPHA-101"}
    result = _compiler(tmp_path, StepAgent(), key).run(FieldDriver(app), params)
    assert (
        result.outcome is AutoRunOutcome.STOPPED and "reopened:#name" in result.reason
    )

    ok = _compiler(tmp_path / "b", StepAgent(), key).run(
        FieldDriver(FakeApp()), _params(2)
    )
    assert ok.verified and ok.compiled


def _typing(values: dict[str, str]) -> Any:
    def script(driver: Any, params: dict[str, str]) -> None:
        driver.click("#new")
        for target, value in values.items():
            driver.fill(target, value.format(**params))
        driver.submit("#save")

    return script


def test_formatted_value_is_not_compiled_as_a_literal(tmp_path, app, key):
    script = _typing(
        {"#name": "Batch {name}", "#email": "{email}", "#member_id": "{member_id}"}
    )
    params = {**_params(1), "name": "amber"}
    result = _compiler(tmp_path, script, key).run(FakeDriver(app), params)
    assert result.verified and not result.compiled
    assert "built from name" in result.reason


def test_undeclared_literal_is_not_compiled_but_a_declared_constant_is(
    tmp_path, app, key
):
    app.fields = app.fields | {"#plan"}
    values = {
        "#name": "{name}",
        "#email": "{email}",
        "#member_id": "{member_id}",
        "#plan": "gold",
    }
    first = _compiler(tmp_path / "a", _typing(values), key).run(
        FakeDriver(app), _params(1)
    )
    assert first.verified and not first.compiled and "no parameter" in first.reason

    declared = _compiler(tmp_path / "b", _typing(values), key, constants=("#plan",))
    assert declared.run(FakeDriver(app), _params(2)).compiled
    step = [s for s in declared.load_program().steps if s.target == "#plan"][0]
    assert step.value == "gold" and step.param is None


def test_empty_optional_parameter_is_not_compiled(tmp_path, app, key):
    app.fields = app.fields | {"#notes"}
    values = {"#name": "{name}", "#email": "{email}", "#member_id": "{member_id}"}
    params = {**_params(1), "notes": ""}
    result = _compiler(tmp_path, _typing(values), key).run(FakeDriver(app), params)
    assert result.verified and not result.compiled
    assert "notes" in result.reason and "not typed into any field" in result.reason


def test_record_specific_address_is_not_compiled(tmp_path, app, key):
    def script(driver: Any, params: dict[str, str]) -> None:
        driver.goto(f"https://crm.example/members/{params['member_id']}/edit")
        for name in ("name", "email", "member_id"):
            driver.fill(f"#{name}", params[name])
        driver.submit("#save")

    result = _compiler(tmp_path, script, key).run(GotoDriver(app), _params(1))
    assert result.verified and not result.compiled
    assert "Run 1's record" in result.reason
    assert "M-0001" not in result.reason


def test_step_after_the_save_is_not_run_or_compiled(tmp_path, app, key):
    def script(driver: Any, params: dict[str, str]) -> None:
        driver.click("#new")
        for name in ("name", "email", "member_id"):
            driver.fill(f"#{name}", params[name])
        driver.submit("#save")
        driver.fill("#name", "EDITED AFTER SAVE")

    compiler = _compiler(tmp_path, script, key)
    driver = FakeDriver(app)
    result = compiler.run(driver, _params(1))

    assert result.verified and not result.compiled, result.reason
    assert "after the save" in result.reason
    assert driver.form["#name"] == "Ada Lovelace 1"
    assert compiler.load_program() is None


class _CutOffCommitLease(SharedWorkLease):
    """A lease whose commit answer is cut off mid-body."""

    def commit(self, claim: Any, *, note: str = "") -> bool:
        import http.client

        raise http.client.IncompleteRead(b'{"ok": tr')


def test_settle_error_after_the_save_still_counts_the_save(tmp_path, app, key):
    lease = _CutOffCommitLease(tmp_path / "lease.sqlite3")
    result = _compiler(tmp_path, StepAgent(), key, lease=lease).run(
        FakeDriver(app), _params(1)
    )
    assert result.outcome is AutoRunOutcome.STOPPED and app.save_clicks == 1
    assert result.submits == 1 and result.receipt.dispatched is True
    assert result.receipt.outcome == "uncertain"
    record = lease.status("members", "m-0001")
    assert record.state is LeaseState.PENDING and record.uncertain


def test_settle_error_after_the_save_on_replay_counts_the_save(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)
    assert compiler.run(FakeDriver(app), _params(1)).compiled
    compiler.lease = _CutOffCommitLease(tmp_path / "lease.sqlite3")
    result = compiler.run(FakeDriver(app), _params(2))
    assert result.outcome is AutoRunOutcome.STOPPED and app.save_clicks == 2
    assert result.submits == 1 and result.receipt.outcome == "uncertain"


def test_receipt_holds_a_digest_of_the_item_key(tmp_path, app, key):
    result = _compiler(tmp_path, StepAgent(), key).run(FakeDriver(app), _params(1))
    identity = result.receipt.identity
    assert "item_key" not in identity and len(identity["item_key_sha256"]) == 64
    assert "m-0001" not in json.dumps(dict(identity))


def test_signing_key_false_gives_unsigned_receipts_without_an_error(tmp_path, app):
    compiler = auto_compile(
        StepAgent(),
        workflow_id="new-member",
        app="members",
        cache_dir=tmp_path,
        signing_key=False,
        settle_options=FAST_SETTLE,
        safe_clicks=("#new",),
    )
    first = compiler.run(FakeDriver(app), _params(1))
    assert first.verified and first.compiled
    assert first.receipt.signature is None


def test_wrap_bridge_keeps_the_outer_signer_and_lease(tmp_path, key):
    lease = SharedWorkLease(tmp_path / "outer.sqlite3")
    compiler = openadapt.wrap(
        StepAgent(),
        auto_compile={"workflow_id": "w", "signing_key": None, "lease": None},
        signing_key=key,
        work_lease=lease,
    )
    assert compiler.signing_key is key and compiler.lease is lease
    with pytest.raises(TypeError, match="both set"):
        openadapt.wrap(
            StepAgent(),
            auto_compile={
                "workflow_id": "w",
                "signing_key": Ed25519PrivateKey.generate(),
            },
            signing_key=key,
        )
    with pytest.raises(Exception):  # a bad key fails before any run
        openadapt.wrap(StepAgent(), auto_compile="w", signing_key=12345)


def test_two_concurrent_repairs_replace_the_program_once(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)
    assert compiler.run(FakeDriver(app), _params(1)).compiled
    old = compiler.load_program()
    barrier = threading.Barrier(8)
    results: list[Any] = []

    def repair(n: int) -> None:
        import dataclasses

        new = dataclasses.replace(old, source_trace_sha256=f"{n:064x}")
        barrier.wait()
        results.append(compiler._save_program(new, replacing=old))

    threads = [threading.Thread(target=repair, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(r is not None for r in results) == 1


# ---------------------------------------------------------------------------
# evidence must come from the field itself
# ---------------------------------------------------------------------------


class FooterDriver(FakeDriver):
    """The reopened record is read as page text, and its help footer repeats
    the typed email whether or not the store kept it."""

    def reopen_text(self, params: dict[str, Any]) -> str:
        rec = super().reopen_text(params)
        return (
            "Member record: "
            + " ".join(rec.values())
            + (f" Questions? Write to {params['email']}")
        )


def test_dropped_value_in_a_reopened_help_footer_is_not_verified(tmp_path, app, key):
    app.drop_on_save = "#email"
    compiler = _compiler(tmp_path, StepAgent(), key)

    result = compiler.run(FooterDriver(app), _params(1))

    assert result.outcome is AutoRunOutcome.STOPPED, result.reason
    assert "reopened:#email" in result.reason and not result.compiled
    assert result.receipt.outcome == "uncertain" and not result.receipt.verified
    assert compiler.load_program() is None
    assert _lease_state(tmp_path, "m-0001").uncertain


def test_reopened_page_text_never_verifies_even_when_every_value_is_kept(
    tmp_path, app, key
):
    result = _compiler(tmp_path, StepAgent(), key).run(FooterDriver(app), _params(1))
    assert result.outcome is AutoRunOutcome.STOPPED and not result.compiled
    assert "reopened:#name" in result.reason and "reopened:#email" in result.reason


class ChromeDriver(ScreenOnlyDriver):
    """A screen whose page chrome shows the email before and after the save;
    the banner after the save shows only what the store kept."""

    def click(self, target: str) -> None:
        super().click(target)
        if target == "#save":
            kept = self.app.records[-1]
            self.screen = "Member saved. " + " ".join(kept.values())

    def screen_text(self) -> str:
        return f"{self.screen} Help: {self.footer}"

    footer = ""


def test_value_already_in_the_pre_save_page_chrome_is_not_evidence(tmp_path, app, key):
    app.drop_on_save = "#email"
    driver = ChromeDriver(app)
    driver.footer = _params(1)["email"]
    compiler = _compiler(tmp_path, StepAgent(), key, require_reopen=False)

    result = compiler.run(driver, _params(1))

    assert result.outcome is AutoRunOutcome.STOPPED, result.reason
    assert "post_save_screen:#email" in result.reason
    assert compiler.load_program() is None

    clean = ChromeDriver(FakeApp())
    clean.footer = "help@example.org"
    other = _compiler(tmp_path / "b", StepAgent(), key, require_reopen=False)
    assert other.run(clean, _params(2)).verified


def test_playwright_reopen_reads_each_field_from_its_own_element():
    class Locator:
        def __init__(self, tab: Any, sel: str) -> None:
            self.tab, self.sel = tab, sel

        def count(self) -> int:
            return {"#rec-email": 1, "#name": 1, "#dup": 2}.get(self.sel, 0)

        def element_handle(self, timeout: float) -> Any:
            return self

        def evaluate(self, _js: str) -> str:
            return {"#rec-email": "ada@example.org", "#name": "Ada"}[self.sel]

    class Tab:
        def goto(self, url, timeout):
            pass

        def locator(self, sel):
            return Locator(self, sel)

        def evaluate(self, _js: str, handles: list[Any]) -> list[bool]:
            return [True for _ in handles]

        def inner_text(self, sel, timeout):
            return "Ada ada@example.org Questions? ada@example.org"

        def close(self):
            pass

    class Context:
        def new_page(self):
            return Tab()

    class Page:
        context = Context()

    fields = {"#name": "name", "#email": "email", "#tier": None}
    driver = PlaywrightDriver(Page(), reopen_url="https://h/m/{member_id}")
    # Without reopen_fields each field is read from the selector it was typed into.
    read = driver.read_reopened({"member_id": "1"}, fields)
    assert read.fields == {"#name": "Ada"}
    # The page's text comes back apart from the fields, for error words.
    assert read.page_text.startswith("Ada ada@example.org")
    mapped = PlaywrightDriver(
        Page(),
        reopen_url="https://h/m/{member_id}",
        reopen_fields={"email": "#rec-email", "#tier": "#dup"},
    )
    # A field mapped by parameter is read there; an ambiguous one is left out.
    assert mapped.read_reopened({"member_id": "1"}, fields).fields == {
        "#email": "ada@example.org"
    }


def test_playwright_reopen_fn_mapping_is_kept_not_turned_into_text():
    record = {"#email": "ada@example.org"}
    driver = PlaywrightDriver(object(), reopen_fn=lambda _p: record)
    assert driver.reopen_text({}) == record
    assert driver.read_reopened({}, {"#email": "email"}) == record


# ---------------------------------------------------------------------------
# every click is authorized and probed when it is sent
# ---------------------------------------------------------------------------


def test_safe_click_that_now_submits_is_refused_on_run1(tmp_path, app, key):
    seen: list[Any] = []
    driver = ProbingDriver(app)
    driver.submits = frozenset({"#save", "#new"})  # "#new" is listed but saves

    def gate(card: Any) -> bool:
        seen.append(card)
        return True

    result = _compiler(tmp_path, StepAgent(), key, on_before_commit=gate).run(
        driver, _params(1)
    )

    assert result.outcome is AutoRunOutcome.STOPPED, result.reason
    assert "listed in safe_clicks but the page reports it submits" in result.reason
    assert app.save_clicks == 0 and result.submits == 0 and not seen
    assert result.receipt.outcome == "blocked"


def test_click_whose_role_cant_be_read_is_refused_on_run1(tmp_path, app, key):
    class Broken(FakeDriver):
        def is_submit_control(self, target: str) -> bool:
            raise TimeoutError("probe timed out")

    result = _compiler(tmp_path, StepAgent(), key).run(Broken(app), _params(1))
    assert result.outcome is AutoRunOutcome.STOPPED and app.save_clicks == 0
    assert "could not be read" in result.reason


def test_replayed_click_no_longer_in_safe_clicks_is_not_sent(tmp_path, app, key):
    assert (
        _compiler(tmp_path, StepAgent(), key).run(FakeDriver(app), _params(1)).compiled
    )
    # Same cache, the list cleared, and a driver with no role probe.
    strict = _compiler(tmp_path, StepAgent(), key, safe_clicks=())
    clicks: list[str] = []

    class Counting(FakeDriver):
        def click(self, target: str) -> None:
            clicks.append(target)
            super().click(target)

    result = strict.run(Counting(app), _params(2))

    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "not in safe_clicks" in result.reason
    assert clicks == [] and app.save_clicks == 1 and app.commits_for("M-0002") == 0
    assert _lease_state(tmp_path, "m-0002").state is LeaseState.RELEASED


# ---------------------------------------------------------------------------
# obligations come from this run's values
# ---------------------------------------------------------------------------


def test_field_empty_on_run1_is_checked_when_run2_types_into_it(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)
    first = compiler.run(FakeDriver(app), {**_params(1), "email": ""})
    assert first.verified and first.compiled, first.reason
    app.drop_on_save = "#email"

    result = compiler.run(FakeDriver(app), _params(2))

    assert result.outcome is AutoRunOutcome.STOPPED, result.reason
    assert "reopened:#email" in result.reason and result.submits == 1
    assert result.receipt.outcome != "confirmed"


def test_untyped_parameter_is_not_exempt_when_no_key_is_declared(tmp_path, app, key):
    """``name`` and ``notes``: no ID-like name, so both are key fields only by
    the fallback. ``notes`` was skipped on Run 1; it must not be dropped on
    every later run."""
    app.fields = {"#name"}

    def script(driver: Any, params: dict[str, str]) -> None:
        driver.click("#new")
        driver.fill("#name", params["name"])
        driver.submit("#save")

    class NameDriver(FakeDriver):
        def reopen_text(self, params: dict[str, Any]) -> dict[str, str]:
            for rec in self.app.records:
                if rec.get("#name") == params["name"]:
                    return dict(rec)
            return {}

    compiler = _compiler(tmp_path, script, key)
    result = compiler.run(NameDriver(app), {"name": "Ada", "notes": ""})
    assert result.verified and not result.compiled
    assert "notes" in result.reason and compiler.load_program() is None


# ---------------------------------------------------------------------------
# replay can't open Run 1's record or change a constant
# ---------------------------------------------------------------------------


def test_record_id_inside_a_path_segment_is_not_compiled(tmp_path, app, key):
    def script(driver: Any, params: dict[str, str]) -> None:
        driver.goto(f"https://crm.example/records/row_{params['member_id']}")
        for name in ("name", "email", "member_id"):
            driver.fill(f"#{name}", params[name])
        driver.submit("#save")

    params = {**_params(1), "member_id": "101"}
    result = _compiler(tmp_path, script, key).run(GotoDriver(app), params)
    assert result.verified and not result.compiled
    assert "Run 1's record" in result.reason


def test_record_specific_selector_is_not_compiled(tmp_path, app, key):
    app.fields = app.fields | {"#row-101-note"}

    def script(driver: Any, params: dict[str, str]) -> None:
        driver.click("#new")
        for name in ("name", "email", "member_id"):
            driver.fill(f"#{name}", params[name])
        driver.fill(f"#row-{params['member_id']}-note", params["name"])
        driver.submit("#save")

    params = {**_params(1), "member_id": "101"}
    result = _compiler(tmp_path, script, key).run(FakeDriver(app), params)
    assert result.verified and not result.compiled
    assert "selector holds the value of member_id" in result.reason


def test_declared_constant_is_never_bound_to_a_parameter(tmp_path, app, key):
    app.fields = app.fields | {"#color", "#shade"}
    values = {
        "#name": "{name}",
        "#email": "{email}",
        "#member_id": "{member_id}",
        "#color": "amber",
        "#shade": "{shade}",
    }
    compiler = _compiler(tmp_path, _typing(values), key, constants=("#color",))
    assert compiler.run(FakeDriver(app), {**_params(1), "shade": "amber"}).compiled
    step = [s for s in compiler.load_program().steps if s.target == "#color"][0]
    assert step.value == "amber" and step.param is None

    result = compiler.run(FakeDriver(app), {**_params(2), "shade": "blue"})

    assert result.verified, result.reason
    assert app.records[-1]["#color"] == "amber"
    assert app.records[-1]["#shade"] == "blue"


# ---------------------------------------------------------------------------
# repair and sign-off payloads carry only control metadata
# ---------------------------------------------------------------------------


def test_mask_dom_drops_record_data_outside_control_metadata():
    page = (
        "<table><tr><td>Outpatient</td><td>R-77812</td></tr></table>"
        '<form data-rec-r77812="1"><rec-r77812>x</rec-r77812>'
        '<label for="email">Email</label>'
        '<input id="email" name="email" value="outpatient" data-row-r77812="y">'
        '<select name="plan"><option>Grace Hopper</option></select>'
        '<button id="save" type="submit">Save</button></form>'
    )
    masked, _tokens = mask_dom_for_repair(
        page, ["Ada"], trusted_words=["email", "save", "submit"]
    )
    assert "r77812" not in masked.lower() and "outpatient" not in masked.lower()
    assert "grace" not in masked.lower() and "<td" not in masked
    assert 'name="email"' in masked and ">Save</button>" in masked


def test_drift_repair_may_answer_with_a_local_control_id(tmp_path, app, key):
    def repair(twin: str, failed: str) -> str | None:
        found = re.search(r'name="email" data-oa-control="(c\d+)"', twin)
        return found.group(1) if found else None

    class NamedDriver(FakeDriver):
        def dom(self) -> str:
            return (
                '<form><input id="name"><input id="email_address" name="email">'
                '<input id="member_id"></form>'
            )

    compiler = _compiler(
        tmp_path,
        StepAgent(),
        key,
        on_drift_repair=repair,
        repair_labels=("email",),
    )
    assert compiler.run(NamedDriver(app), _params(1)).verified
    app.fields = (app.fields - {"#email"}) | {"#email_address"}
    app.renamed = {"#email_address": "#email"}

    healed = compiler.run(NamedDriver(app), _params(2))

    assert healed.verified, healed.reason
    assert healed.repaired == (("#email", "#email_address"),)


def test_card_never_carries_a_record_specific_selector():
    from openadapt.auto_compile import zero_phi_prepare_card

    card = StagedCard(
        workflow_id="new-member",
        app="members",
        item_key="m-0001",
        commit_target="#save-r98765",
        fields={"#row-r98765-email": "ada@example.org"},
        params={"email": "ada@example.org", "member_id": "M-0001"},
        steps=(),
    )
    out = zero_phi_prepare_card(card)
    blob = json.dumps(out).lower()
    assert "r98765" not in blob
    assert out["control_selectors"] == {"0": "control_0"}
    assert out["control_labels"] == {"0": "field 0"}
    assert out["staged_bindings"] == {"0": "$email"}


# ---------------------------------------------------------------------------
# a save always returns its receipt
# ---------------------------------------------------------------------------


def test_non_ed25519_pem_is_refused_before_any_run(tmp_path, app):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    with pytest.raises(TypeError, match="Ed25519"):
        auto_compile(StepAgent(), workflow_id="w", cache_dir=tmp_path, signing_key=pem)
    path = tmp_path / "ec.pem"
    path.write_bytes(pem)
    with pytest.raises(TypeError, match="Ed25519"):
        auto_compile(StepAgent(), workflow_id="w", cache_dir=tmp_path, signing_key=path)
    assert app.save_clicks == 0


def test_program_write_error_still_returns_the_saves_receipt(
    tmp_path, app, key, monkeypatch
):
    import openadapt.auto_compile as ac

    def broken_replace(_src: Any, _dst: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(ac.os, "replace", broken_replace)
    compiler = _compiler(tmp_path, StepAgent(), key)

    result = compiler.run(FakeDriver(app), _params(1))

    assert result.verified and not result.compiled, result.reason
    assert "was not written" in result.reason
    assert result.submits == 1 and app.save_clicks == 1
    assert _trusted(result.receipt, key)
    assert compiler.load_program() is None
    assert not list((tmp_path / "programs").glob("*.tmp"))
    assert _lease_state(tmp_path, "m-0001").state is LeaseState.COMMITTED


# ---------------------------------------------------------------------------
# the program lock belongs to its holder
# ---------------------------------------------------------------------------


def test_program_lock_is_never_taken_from_a_live_holder(tmp_path, monkeypatch):
    import openadapt.auto_compile as ac

    lock = tmp_path / "p.lock"
    entered = threading.Event()
    leave = threading.Event()

    def holder() -> None:
        with ac._file_lock(lock):
            entered.set()
            leave.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    assert entered.wait(5)
    real_time = time.time
    # Long past the old 60-second staleness rule: the holder is still alive.
    monkeypatch.setattr(ac.time, "time", lambda: real_time() + 3600)
    with pytest.raises(TimeoutError):
        with ac._file_lock(lock, timeout_s=0.2):
            pass
    leave.set()
    thread.join(5)
    # The first holder's exit leaves the file and frees the lock.
    assert lock.exists()
    with ac._file_lock(lock, timeout_s=1.0):
        pass


# ---------------------------------------------------------------------------
# Codex re-review at e60bb423: each finding has its own test below
# ---------------------------------------------------------------------------


class ParamKeyedDriver(FakeDriver):
    """The reopened record is read by parameter name, not by selector."""

    def reopen_text(self, params: dict[str, Any]) -> dict[str, str]:
        rec = super().reopen_text(params)
        names = {"#name": "name", "#email": "email", "#member_id": "member_id"}
        return {names[k]: v for k, v in rec.items() if k in names}


def test_one_stored_value_never_stands_for_two_fields(tmp_path, app, key):
    """Two fields typed from one parameter; the store drops the billing one.
    The one ``email`` entry of the reopened record can't vouch for both."""

    def script(driver: Any, params: dict[str, str]) -> None:
        driver.click("#new")
        for name in ("name", "email", "member_id"):
            driver.fill(f"#{name}", params[name])
        driver.fill("#billing_email", params["email"])
        driver.submit("#save")

    app.fields |= {"#billing_email"}
    app.drop_on_save = "#billing_email"
    compiler = _compiler(tmp_path, script, key)

    result = compiler.run(ParamKeyedDriver(app), _params(1))

    assert result.outcome is AutoRunOutcome.STOPPED, result.reason
    assert "reopened:#billing_email" in result.reason
    assert not result.compiled and compiler.load_program() is None
    # Read field by field, both fields kept: verified and compiled.
    app.drop_on_save = None
    kept = _compiler(tmp_path / "kept", script, key).run(FakeDriver(app), _params(2))
    assert kept.verified and kept.compiled, kept.reason


def test_playwright_reopen_never_reads_two_fields_from_one_element():
    class Locator:
        def __init__(self, sel: str) -> None:
            self.sel = sel

        def count(self) -> int:
            return 1

        def element_handle(self, timeout: float) -> Any:
            return element  # every selector finds the same element

        def evaluate(self, _js: str) -> str:
            return "ada@example.org"

    element = Locator("#e")

    class Tab:
        def goto(self, url, timeout):
            pass

        def locator(self, sel):
            return Locator(sel)

        def evaluate(self, _js: str, handles: list[Any]) -> list[bool]:
            return [handles.count(h) == 1 for h in handles]

        def inner_text(self, sel, timeout):
            return ""

        def close(self):
            pass

    class Page:
        class context:  # noqa: N801
            @staticmethod
            def new_page():
                return Tab()

    driver = PlaywrightDriver(
        Page(), reopen_url="https://h/m/{member_id}", reopen_fields={"email": "#e"}
    )
    read = driver.read_reopened(
        {"member_id": "1"}, {"#email": "email", "#billing_email": "email"}
    )
    assert read.fields == {}


def test_repair_into_another_stored_field_never_verifies_itself(tmp_path, app, key):
    """The email input is renamed and the repair answers the notes box. The
    store keeps the email in notes; the check reads the email field itself,
    finds it missing, and the repair is not cached."""
    app.fields |= {"#notes"}
    repair = _Repair("#notes")
    compiler = _compiler(
        tmp_path,
        StepAgent(),
        key,
        on_drift_repair=repair,
        repair_labels=("email",),
    )
    assert compiler.run(FakeDriver(app), _params(1)).verified
    app.fields = (app.fields - {"#email"}) | {"#email_address"}
    before = compiler.program_path.read_bytes()

    result = compiler.run(FakeDriver(app), _params(3))

    assert len(repair.seen) == 1 and app.records[-1]["#notes"] == "ada3@example.org"
    assert result.outcome is AutoRunOutcome.STOPPED, result.reason
    assert "reopened:#email" in result.reason and not result.repaired
    assert compiler.program_path.read_bytes() == before


def test_error_on_the_reopened_page_stops_even_when_fields_hold(tmp_path, app, key):
    from openadapt.auto_compile import ReopenedRecord

    class ErrorPageDriver(FakeDriver):
        def reopen_text(self, params: dict[str, Any]) -> Any:
            return ReopenedRecord(
                fields=super().reopen_text(params), page_text="Error: not saved"
            )

    compiler = _compiler(tmp_path, StepAgent(), key)
    result = compiler.run(ErrorPageDriver(app), _params(1))

    assert result.outcome is AutoRunOutcome.STOPPED
    assert "reopened:error_text" in result.reason
    assert "reopened:#email" not in result.reason  # every field held
    assert not result.compiled


class NoProbeDriver(FakeDriver):
    """A driver that can't say whether an element submits its form."""

    is_submit_control = None


def test_listed_click_needs_the_page_to_say_it_does_not_submit(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)

    cold = compiler.run(NoProbeDriver(app), _params(1))
    assert cold.outcome is AutoRunOutcome.STOPPED and cold.submits == 0
    assert "is_submit_control" in cold.reason and app.save_clicks == 0
    assert _lease_state(tmp_path, "m-0001").state is LeaseState.RELEASED

    assert compiler.run(FakeDriver(app), _params(2)).compiled
    warm = compiler.run(NoProbeDriver(app), _params(3))
    assert warm.outcome is AutoRunOutcome.STOPPED and warm.submits == 0
    assert "is_submit_control" in warm.reason and app.save_clicks == 1


def _v1_program(compiler: AutoCompiler, *, drop: str | None = None) -> None:
    """Rewrite the cached program as a v1 file (no ``field``), optionally
    with an extra parameter that no step types, as an ``ab31a8a1`` cache
    compiled with that parameter empty would have."""
    from openadapt.auto_compile import _sha256

    body = compiler.load_program().body()
    body["schema"] = "openadapt.auto_compile.program/v1"
    for step in body["steps"]:
        step.pop("field", None)
    if drop:
        body["params"] = sorted([*body["params"], drop])
        body["item_key_fields"] = sorted([*body["item_key_fields"], drop])
    compiler.program_path.write_text(json.dumps({**body, "sha256": _sha256(body)}))


def test_older_program_file_is_refused_before_anything_is_typed(tmp_path, app, key):
    """A v1 cache compiled with ``notes`` empty types nothing into notes; it
    is refused, not replayed with a nonempty note."""
    compiler = _compiler(tmp_path, StepAgent(), key)
    assert compiler.run(FakeDriver(app), _params(1)).compiled
    _v1_program(compiler, drop="notes")

    driver = FakeDriver(app)
    result = compiler.run(driver, {**_params(2), "notes": "allergic to latex"})

    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "older program is never replayed" in result.reason
    assert driver.form == {} and app.save_clicks == 1


def test_program_that_types_no_field_for_a_parameter_is_not_replayed(
    tmp_path, app, key
):
    import dataclasses

    compiler = _compiler(tmp_path, StepAgent(), key)
    assert compiler.run(FakeDriver(app), _params(1)).compiled
    program = compiler.load_program()
    widened = dataclasses.replace(
        program,
        params=(*program.params, "notes"),
        item_key_fields=(*program.item_key_fields, "notes"),
    )
    compiler.program_path.write_text(json.dumps(widened.to_json()))

    driver = FakeDriver(app)
    result = compiler.run(driver, {**_params(2), "notes": "allergic to latex"})

    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "types no field for notes" in result.reason and driver.form == {}


class StaleClearDriver(FakeDriver):
    """A store that ignores a cleared email and keeps the old address."""

    def reopen_text(self, params: dict[str, Any]) -> dict[str, str]:
        rec = super().reopen_text(params)
        if rec.get("#email") == "":
            rec["#email"] = "old@example.org"
        return rec


def test_cleared_field_must_be_empty_in_the_reopened_record(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)
    assert compiler.run(FakeDriver(app), _params(1)).compiled

    stale = compiler.run(StaleClearDriver(app), {**_params(2), "email": ""})
    assert stale.outcome is AutoRunOutcome.STOPPED, stale.reason
    assert "reopened:#email" in stale.reason and stale.submits == 1

    honored = compiler.run(FakeDriver(app), {**_params(3), "email": ""})
    assert honored.verified, honored.reason


class RowSaveDriver(FakeDriver):
    """Each record row has its own save button, ``#save-<member id>``."""

    def click(self, target: str) -> None:
        super().click("#save" if target.startswith("#save-") else target)

    def is_submit_control(self, target: str) -> bool:
        return target.startswith("#save")


def test_save_selector_naming_run1s_record_is_not_compiled(tmp_path, app, key):
    def script(driver: Any, params: dict[str, str]) -> None:
        driver.click("#new")
        for name in ("name", "email", "member_id"):
            driver.fill(f"#{name}", params[name])
        driver.submit(f"#save-{params['member_id']}")

    compiler = _compiler(tmp_path, script, key)
    result = compiler.run(RowSaveDriver(app), _params(1))

    assert result.verified and not result.compiled
    assert "save selector holds the value of member_id" in result.reason
    assert compiler.load_program() is None


def test_repaired_selector_holding_a_record_value_is_refused(tmp_path, app, key):
    # "M-0003" sits inside a longer word, so a whole-word match misses it.
    compiler = _drift(tmp_path, app, key, _Repair("#rowM-0003-email"))
    before = compiler.program_path.read_bytes()

    result = compiler.run(FakeDriver(app), _params(3))

    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "names a typed value" in result.reason
    assert compiler.program_path.read_bytes() == before


def test_mask_dom_hides_an_unrelated_records_category():
    page = (
        '<form><label>Outpatient <input id="visit" aria-label="Outpatient '
        'visit" placeholder="outpatient"></label><button>Outpatient</button>'
        "</form>"
    )
    masked, _ = mask_dom_for_repair(page, [])
    assert "outpatient" not in masked.lower()
    # A word the caller lists (its repair_labels) stays readable.
    trusted, _ = mask_dom_for_repair(page, [], trusted_words=["outpatient"])
    assert "Outpatient" in trusted


def test_drift_repair_never_sees_a_category_from_the_page(tmp_path, app, key):
    seen: list[str] = []

    class CategoryDriver(FakeDriver):
        def dom(self) -> str:
            return (
                '<form><label>Outpatient <input id="email_address" '
                'aria-label="Outpatient"></label></form>'
            )

    def repair(twin: str, failed: str) -> str | None:
        seen.append(twin)
        return None

    compiler = _drift(tmp_path, app, key, repair)
    compiler.run(CategoryDriver(app), _params(3))
    assert seen and "outpatient" not in seen[0].lower()


def test_card_never_carries_a_category_word_from_a_selector():
    from openadapt.auto_compile import zero_phi_prepare_card

    card = StagedCard(
        workflow_id="new-member",
        app="members",
        item_key="m-0001",
        commit_target="#save-outpatient",
        fields={"#outpatient-email": "ada@example.org"},
        params={"email": "ada@example.org", "member_id": "M-0001"},
        steps=(),
    )
    out = zero_phi_prepare_card(card)
    assert "outpatient" not in json.dumps(out).lower()
    assert out["control_labels"] == {"0": "field 0"}


def test_cold_publisher_never_overwrites_a_newer_program(tmp_path, app, key):
    """While Run 1 is in flight another worker publishes a program and repairs
    it. Run 1 still saves, but leaves the newer program in place."""
    import dataclasses

    seed = _compiler(tmp_path / "seed", StepAgent(), key)
    assert seed.run(FakeDriver(app), _params(9)).compiled
    program = seed.load_program()
    repaired = dataclasses.replace(
        program,
        steps=tuple(
            dataclasses.replace(s, target="#email_address")
            if s.target == "#email"
            else s
            for s in program.steps
        ),
    )
    holder: dict[str, AutoCompiler] = {}

    def script(driver: Any, params: dict[str, str]) -> None:
        # The other worker publishes while this run is still typing.
        assert holder["c"]._save_program(repaired) is not None
        driver.click("#new")
        for name in ("name", "email", "member_id"):
            driver.fill(f"#{name}", params[name])
        driver.submit("#save")

    compiler = _compiler(tmp_path, script, key)
    holder["c"] = compiler
    result = compiler.run(FakeDriver(app), _params(1))

    assert result.verified and not result.compiled, result.reason
    assert "another worker published one first" in result.reason
    assert compiler.load_program().sha256 == repaired.sha256


# ---------------------------------------------------------------------------
# review findings on 6da29f41 (Codex), one test each
# ---------------------------------------------------------------------------


class ApprovalPageDriver(FakeDriver):
    """The reopened record's page text is ``page_text``; its fields hold."""

    page_text = ""

    def reopen_text(self, params: dict[str, Any]) -> Any:
        from openadapt.auto_compile import ReopenedRecord

        return ReopenedRecord(
            fields=super().reopen_text(params), page_text=self.page_text
        )


def test_error_word_on_the_form_still_counts_on_a_later_reopened_record(
    tmp_path, app, key
):
    """Run 1's form says "required", so the old program dropped that word for
    good. Run 2's reopened record says "Approval required": it stops."""
    compiler = _compiler(tmp_path, StepAgent(), key)
    assert compiler.run(ApprovalPageDriver(app), _params(1)).compiled

    driver = ApprovalPageDriver(app)
    driver.page_text = "Member record. Approval required"
    result = compiler.run(driver, _params(2))

    assert result.outcome is AutoRunOutcome.STOPPED, result.reason
    assert "reopened:error_text" in result.reason and result.submits == 1


def test_error_word_shown_on_run1s_reopened_record_is_its_floor(tmp_path, app, key):
    """A label line Run 1's verified reopened record already showed once
    (matching the form) may show once again, not twice."""
    driver = LabelledFormDriver(app)
    driver.page_text = "Email (required)"
    compiler = _compiler(tmp_path, StepAgent(), key)
    assert compiler.run(driver, _params(1)).compiled
    assert list(compiler.load_program().reopened_error_lines.values()) == [1]

    same = LabelledFormDriver(app)
    same.page_text = "Email (required)"
    assert compiler.run(same, _params(2)).verified

    more = LabelledFormDriver(app)
    more.page_text = "Email (required)\nEmail (required)"
    stopped = compiler.run(more, _params(3))
    assert stopped.outcome is AutoRunOutcome.STOPPED
    assert "reopened:error_text" in stopped.reason


def _overwriting(second: str) -> Any:
    """Types the email, then types parameter ``second`` over it."""

    def script(driver: Any, params: dict[str, str]) -> None:
        driver.click("#new")
        driver.fill("#name", params["name"])
        driver.fill("#email", params["email"])
        driver.fill("#email", params[second])
        driver.fill("#member_id", params["member_id"])
        driver.submit("#save")

    return script


def test_parameter_typed_then_overwritten_is_never_saved(tmp_path, app, key):
    params = {**_params(1), "backup_email": "ops@example.org"}
    compiler = _compiler(tmp_path, _overwriting("backup_email"), key)

    result = compiler.run(FakeDriver(app), params)

    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "value of email was typed and then overwritten" in result.reason
    assert app.save_clicks == 0 and compiler.load_program() is None


def test_program_whose_only_fill_for_a_parameter_is_overwritten_is_not_replayed(
    tmp_path, app, key
):
    import dataclasses

    from openadapt.auto_compile import ProgramStep

    compiler = _compiler(tmp_path, StepAgent(), key)
    assert compiler.run(FakeDriver(app), _params(1)).compiled
    program = compiler.load_program()
    steps = list(program.steps)
    at = next(i for i, s in enumerate(steps) if s.target == "#email") + 1
    steps.insert(at, ProgramStep("fill", "#email", param="backup", field="#email"))
    widened = dataclasses.replace(
        program, steps=tuple(steps), params=(*program.params, "backup")
    )
    compiler.program_path.write_text(json.dumps(widened.to_json()))

    driver = FakeDriver(app)
    result = compiler.run(driver, {**_params(2), "backup": "ops@example.org"})

    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "types no field for email" in result.reason and driver.form == {}


def test_cleared_field_on_a_same_screen_check_is_not_verified(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key, require_reopen=False)
    assert compiler.run(ScreenOnlyDriver(app), _params(1)).compiled

    result = compiler.run(ScreenOnlyDriver(app), {**_params(2), "email": ""})

    assert result.outcome is AutoRunOutcome.STOPPED, result.reason
    assert "post_save_screen:#email" in result.reason
    assert result.receipt.identity["result"] != "VERIFIED"


class ShortRowSaveDriver(FakeDriver):
    """Each record row has its own save button, ``#save<member id>``."""

    def click(self, target: str) -> None:
        super().click("#save" if target.startswith("#save") else target)

    def is_submit_control(self, target: str) -> bool:
        return target.startswith("#save")


def test_short_record_id_inside_the_save_selector_is_not_compiled(tmp_path, app, key):
    def script(driver: Any, params: dict[str, str]) -> None:
        driver.click("#new")
        for name in ("name", "email", "member_id"):
            driver.fill(f"#{name}", params[name])
        driver.submit(f"#save{params['member_id']}")

    compiler = _compiler(tmp_path, script, key)
    result = compiler.run(ShortRowSaveDriver(app), {**_params(1), "member_id": "7"})

    assert result.verified and not result.compiled
    assert "save selector holds the value of member_id" in result.reason
    assert compiler.load_program() is None


def test_short_value_rule_splits_letters_and_digits_only_for_record_ids():
    from openadapt.auto_compile import _holds

    assert _holds("#save7", "7", record=True)
    assert _holds("#row7-edit", "7", record=True)
    assert _holds("#save17", "7", record=True)
    # A short value that doesn't name the record keeps the whole-word rule,
    # so a quantity of 1 doesn't refuse every /api/v1/ address.
    assert not _holds("https://crm.example/api/v1/new", "1")


def test_repair_naming_a_short_record_id_is_refused(tmp_path, app, key):
    compiler = _drift(tmp_path, app, key, _Repair("#email8"))
    before = compiler.program_path.read_bytes()

    result = compiler.run(FakeDriver(app), {**_params(8), "member_id": "8"})

    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "names a typed value" in result.reason
    assert compiler.program_path.read_bytes() == before


class OutpatientDriver(GotoDriver):
    """A page whose renamed email box sits under an "Outpatient" caption."""

    def dom(self) -> str:
        return (
            '<form><label>Outpatient <input id="email_address" '
            'aria-label="Outpatient email"></label></form>'
        )


def test_words_of_recorded_addresses_never_reach_the_repair_hook(tmp_path, app, key):
    """Run 1 opened ``/outpatient/new``; that word is still masked on the
    page the repair hook sees, unless the caller lists it in repair_labels."""

    def script(driver: Any, params: dict[str, str]) -> None:
        driver.goto("https://crm.example/outpatient/new")
        for name in ("name", "email", "member_id"):
            driver.fill(f"#{name}", params[name])
        driver.submit("#save")

    for labels, shown in (((), False), (("outpatient",), True)):
        repair = _Repair(None)
        compiler = _compiler(
            tmp_path / str(shown),
            script,
            key,
            on_drift_repair=repair,
            repair_labels=labels,
        )
        assert compiler.run(GotoDriver(FakeApp()), _params(1)).compiled
        drifted = FakeApp()
        drifted.fields = (drifted.fields - {"#email"}) | {"#email_address"}
        compiler.run(OutpatientDriver(drifted), _params(2))
        twin = repair.seen[0][0]
        assert ("outpatient" in twin.lower()) is shown


# ---------------------------------------------------------------------------
# review findings on 2110fabe (Codex), one test each
# ---------------------------------------------------------------------------


class LabelledFormDriver(ApprovalPageDriver):
    """A form that labels its email box "Email (required)" on its own line."""

    def click(self, target: str) -> None:
        super().click(target)
        if target == "#new":
            self.screen = "New member\nName\nEmail (required)\nMember ID"


def _row_save(driver: Any, params: dict[str, str]) -> None:
    """Saves through the row button ``#save<member id>``."""
    driver.click("#new")
    for name in ("name", "email", "member_id"):
        driver.fill(f"#{name}", params[name])
    driver.submit(f"#save{params['member_id']}")


def test_letter_record_id_inside_the_save_selector_is_not_compiled(tmp_path, app, key):
    """Record ``Q`` saved through ``#saveQ``: a replay for ``Z`` would click
    Q's button, so the trace is not compiled and ``Z`` is never replayed."""
    compiler = _compiler(tmp_path, _row_save, key)
    result = compiler.run(ShortRowSaveDriver(app), {**_params(1), "member_id": "Q"})

    assert result.verified and not result.compiled, result.reason
    assert "save selector holds the value of member_id" in result.reason
    assert compiler.load_program() is None
    from openadapt.auto_compile import _holds

    assert _holds("#saveQ", "Q", record=True) and _holds("#saveq", "Q", record=True)


def test_target_holding_a_record_id_compiles_only_when_declared_reusable(
    tmp_path, app, key
):
    """Record ``e`` is inside ``#email`` and ``#save``. Those targets are the
    same for every record only when the caller says so in reusable_targets;
    a cached program that relied on a target no longer listed is refused."""
    targets = ("#new", "#name", "#email", "#member_id", "#save")
    params = {**_params(1), "member_id": "e"}

    refused = _compiler(tmp_path / "a", StepAgent(), key)
    first = refused.run(FakeDriver(app), params)
    assert first.verified and not first.compiled
    assert "holds the value of member_id" in first.reason

    compiler = _compiler(tmp_path / "b", StepAgent(), key, reusable_targets=targets)
    assert compiler.run(FakeDriver(app), {**params, "member_id": "em"}).compiled
    program = compiler.load_program()
    assert set(program.reusable_targets) == {"#email", "#member_id"}

    narrowed = _compiler(
        tmp_path / "b", StepAgent(), key, reusable_targets=("#new", "#save")
    )
    driver = FakeDriver(app)
    stale = narrowed.run(driver, {**_params(3), "member_id": "M-0003"})
    assert stale.outcome is AutoRunOutcome.STOPPED and stale.submits == 0
    assert "not in reusable_targets" in stale.reason and driver.form == {}


def test_repair_naming_a_letter_record_id_is_refused(tmp_path, app, key):
    compiler = _drift(tmp_path, app, key, _Repair("#emailQ"))
    before = compiler.program_path.read_bytes()

    result = compiler.run(FakeDriver(app), {**_params(8), "member_id": "Q"})

    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "names a typed value" in result.reason
    assert compiler.program_path.read_bytes() == before


def test_one_reopened_entry_never_counts_as_a_field_name_and_an_alias():
    """``email`` is one field's own key and another field's parameter. The
    store dropped ``#billing``; the one ``email`` entry can't vouch for both."""
    from openadapt.auto_compile import _ScreenCheck

    check = _ScreenCheck(
        app="a",
        run_id="r",
        expected={"email": "ada@example.org", "#billing": "ada@example.org"},
        markers=DEFAULT_ERROR_MARKERS,
        reopen=lambda _fields: {"email": "ada@example.org"},
        aliases={"#billing": "email"},
    )
    check.read(lambda: "Saved ada@example.org ada@example.org")

    assert not check.passed, check.reason
    assert "reopened:#billing" in check.reason


def test_new_error_sentence_on_run1s_reopened_record_stops(tmp_path, app, key):
    """The form says "required" as a label. Run 1's reopened record says
    "Approval required": a new sentence, not the label, so nothing compiles."""
    driver = ApprovalPageDriver(app)
    driver.page_text = "Member record\nApproval required"
    compiler = _compiler(tmp_path, StepAgent(), key)

    result = compiler.run(driver, _params(1))

    assert result.outcome is AutoRunOutcome.STOPPED, result.reason
    assert "reopened:error_text" in result.reason and result.submits == 1
    assert compiler.load_program() is None


def test_label_learned_on_run1_does_not_cover_a_new_error_sentence(tmp_path, app, key):
    """Run 1's reopened record shows the label "Email (required)" once. A
    replay whose record instead says "Approval required" stops, though the
    word "required" shows once on both."""
    driver = LabelledFormDriver(app)
    driver.page_text = "Email (required)"
    compiler = _compiler(tmp_path, StepAgent(), key)
    assert compiler.run(driver, _params(1)).compiled

    other = LabelledFormDriver(app)
    other.page_text = "Approval required"
    result = compiler.run(other, _params(2))

    assert result.outcome is AutoRunOutcome.STOPPED, result.reason
    assert "reopened:error_text" in result.reason


def test_cleared_parameter_overwritten_before_the_save_is_never_saved(
    tmp_path, app, key
):
    """``email`` is empty: the agent clears the box, then types the backup
    address over it. The save would store the backup, so nothing is sent."""
    params = {**_params(1), "email": "", "backup_email": "ops@example.org"}
    compiler = _compiler(tmp_path, _overwriting("backup_email"), key)

    result = compiler.run(FakeDriver(app), params)

    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "value of email was typed and then overwritten" in result.reason
    assert app.save_clicks == 0 and app.records == []


class RatingDriver(FakeDriver):
    """The renamed email box sits under another record's star rating."""

    def dom(self) -> str:
        return (
            '<form><label>★★★☆☆ <input id="email_address" aria-label="★★★☆☆ +">'
            '</label><button id="save">Save ✓</button></form>'
        )


def test_symbols_from_the_page_never_reach_the_repair_hook(tmp_path, app, key):
    repair = _Repair(None)
    compiler = _drift(tmp_path, app, key, repair)

    compiler.run(RatingDriver(app), _params(3))

    twin, _failed = repair.seen[0]
    assert not set("★☆✓+") & set(twin), twin
    masked, tokens = mask_dom_for_repair(
        "<label>★★★☆☆ Email</label>", [], trusted_words=["Email"]
    )
    assert "★" not in masked and "★★★☆☆" in tokens.values() and "Email" in masked


def test_reopen_address_is_resolved_before_typing_and_reused(tmp_path):
    """A template naming a parameter the run doesn't have fails in
    check_reopen, before the form. A good address is resolved once there and
    the very same string is opened after the save."""
    opened: list[str] = []

    class Tab:
        def goto(self, url, timeout):
            opened.append(url)

        def locator(self, sel):
            raise AssertionError("not reached")

        def inner_text(self, sel, timeout):
            return "Member record"

        def close(self):
            pass

    class Page:
        class context:  # noqa: N801
            @staticmethod
            def new_page():
                return Tab()

    missing = PlaywrightDriver(Page(), reopen_url="https://h/m/{patient_id}")
    with pytest.raises(KeyError, match="patient_id"):
        missing.check_reopen({"member_id": "M 1"})
    relative = PlaywrightDriver(Page(), reopen_url="/m/{member_id}")
    with pytest.raises(ValueError, match="absolute"):
        relative.check_reopen({"member_id": "M 1"})

    answers = iter(["https://h/m/first", "https://h/m/second"])
    driver = PlaywrightDriver(Page(), reopen_url=lambda _p: next(answers))
    assert driver.check_reopen({"member_id": "M 1"}) is True
    assert driver.reopen_text({"member_id": "M 1"}) == "Member record"
    assert opened == ["https://h/m/first"]


def test_reopen_template_missing_a_parameter_stops_before_the_agent(tmp_path, app, key):
    called: list[str] = []

    class MissingParamDriver(FakeDriver):
        def check_reopen(self, params: dict[str, Any]) -> bool:
            return "{patient_id}".format(**params) != ""

    def agent(driver: Any, params: dict[str, str]) -> None:
        called.append("agent")

    compiler = _compiler(tmp_path, agent, key)
    result = compiler.run(MissingParamDriver(app), _params(1))

    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "patient_id" in result.reason and called == []
    assert app.save_clicks == 0


# ---------------------------------------------------------------------------
# review findings on b82f6a7f (Codex), one test each
# ---------------------------------------------------------------------------


def test_css_escaped_record_id_in_selector_is_not_compiled():
    from openadapt.auto_compile import _holds

    assert _holds(r"#saveROW\:42", "ROW:42", record=True)
    assert _holds(r"#saveROW\3a 42", "ROW:42", record=True)


def test_reopened_error_across_newlines_and_matching_typed_value_both_stop(
    tmp_path, app, key
):
    compiler = _compiler(tmp_path, StepAgent(), key)
    assert compiler.run(ApprovalPageDriver(app), _params(1)).compiled

    split_err = ApprovalPageDriver(app)
    split_err.page_text = "Member record\nNot\nsaved"
    res1 = compiler.run(split_err, _params(2))
    assert (
        res1.outcome is AutoRunOutcome.STOPPED and "reopened:error_text" in res1.reason
    )

    same_word = ApprovalPageDriver(app)
    same_word.page_text = "Not saved"
    res2 = compiler.run(same_word, {**_params(3), "name": "Saved"})
    assert (
        res2.outcome is AutoRunOutcome.STOPPED and "reopened:error_text" in res2.reason
    )


def test_second_empty_field_does_not_hide_overwritten_clear(tmp_path, app, key):
    app.fields = set(FIELDS) | {"#notes"}

    def agent(driver: Any, params: dict[str, str]) -> None:
        driver.click("#new")
        driver.fill("#name", params["name"])
        driver.fill("#email", params["email"])
        driver.fill("#email", params["backup_email"])
        driver.fill("#notes", params["notes"])
        driver.fill("#member_id", params["member_id"])
        driver.submit("#save")

    params = {
        **_params(1),
        "email": "",
        "notes": "",
        "backup_email": "ops@example.org",
    }
    compiler = _compiler(tmp_path, agent, key)
    result = compiler.run(FakeDriver(app), params)
    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "overwritten" in result.reason and app.save_clicks == 0


def test_unrelated_hyphens_and_yes_never_reach_repair_hook():
    masked, tokens = mask_dom_for_repair(
        '<form><label>--- <input id="email_box" aria-label="--- Yes"></label></form>',
        [],
    )
    assert "---" not in masked and "Yes" not in masked
    assert {"---", "Yes"} <= set(tokens.values())


def test_reopen_url_bad_port_refused_and_receipt_redacts_record_id(tmp_path, app, key):
    class Tab:
        def close(self) -> None:
            pass

    class Page:
        class context:  # noqa: N801
            @staticmethod
            def new_page() -> Tab:
                return Tab()

    bad_port = PlaywrightDriver(Page(), reopen_url="https://h:abc/m/{member_id}")
    with pytest.raises(ValueError, match="valid absolute"):
        bad_port.check_reopen({"member_id": "SECRET-99"})

    rel = PlaywrightDriver(Page(), reopen_url="/m/{member_id}")
    compiler = _compiler(tmp_path, StepAgent(), key)
    result = compiler.run(rel, {**_params(1), "member_id": "SECRET-99"})
    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "SECRET-99" not in result.reason
    assert "SECRET-99" not in result.receipt.reason


def test_canonical_item_key_separates_pipe_boundaries_and_is_idempotent():
    from openadapt.transducer_concurrency import canonical_item_key

    with pytest.raises(ValueError, match="multi-part"):
        canonical_item_key("NORTH|WEST", "REF-9")
    with pytest.raises(ValueError, match="multi-part"):
        canonical_item_key("", "NORTH|WEST")
    assert canonical_item_key("ORG-1", "M-0001") == "org-1|m-0001"
    assert canonical_item_key("JSON:42") == "json:42"


# ---------------------------------------------------------------------------
# review findings on 7f5b2eee (Codex), one test each
# ---------------------------------------------------------------------------


def test_pipe_in_multi_part_key_stops_before_save(tmp_path, app, key):
    lease = SharedWorkLease(tmp_path / "lease.sqlite3")
    compiler = auto_compile(
        StepAgent(),
        workflow_id="new-member",
        app="members",
        cache_dir=tmp_path / "cache",
        signing_key=key,
        lease=lease,
        key=("name", "member_id"),
        safe_clicks=("#new",),
        settle_options=FAST_SETTLE,
    )
    for bad in (
        {"name": "NORTH|WEST", "email": "ada@example.org", "member_id": "REF-9"},
        {"name": "", "email": "ada@example.org", "member_id": "NORTH|WEST"},
        {"name": "JSON:region", "email": "ada@example.org", "member_id": "42"},
        {"name": "", "email": "ada@example.org", "member_id": "JSON:region"},
    ):
        res = compiler.run(FakeDriver(app), bad)
        assert res.outcome is AutoRunOutcome.STOPPED and res.submits == 0
        assert "multi-part" in res.reason and app.save_clicks == 0

    # Single-field keys starting with json: remain valid and idempotent.
    single = auto_compile(
        StepAgent(),
        workflow_id="single-json",
        app="members",
        cache_dir=tmp_path / "cache-single",
        signing_key=key,
        lease=lease,
        key=("member_id",),
        safe_clicks=("#new",),
        settle_options=FAST_SETTLE,
    )
    row = {"name": "Ada", "email": "ada@example.org", "member_id": "JSON:42"}
    assert single.run(FakeDriver(app), row).verified
    again = single.run(FakeDriver(app), row)
    assert again.outcome is AutoRunOutcome.DUPLICATE_SKIPPED and again.submits == 0


def test_v5_cached_program_is_refused_before_replay(tmp_path, app, key):
    compiler = _compiler(tmp_path, StepAgent(), key)
    assert compiler.run(FakeDriver(app), _params(1)).compiled
    raw = json.loads(compiler.program_path.read_text())
    raw["schema"] = "openadapt.auto_compile.program/v5"
    compiler.program_path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="v6"):
        compiler.load_program()
    res = compiler.run(FakeDriver(app), _params(2))
    assert res.outcome is AutoRunOutcome.STOPPED and res.submits == 0
    assert "v6" in res.reason and app.save_clicks == 1


def test_blank_email_plus_independent_cleared_notes_does_not_compile_both_to_email(
    tmp_path, app, key
):
    app.fields = set(FIELDS) | {"#notes"}

    def agent(driver: Any, params: dict[str, str]) -> None:
        driver.click("#new")
        driver.fill("#name", params["name"])
        driver.fill("#email", params["email"])
        driver.fill("#notes", "")
        driver.fill("#member_id", params["member_id"])
        driver.submit("#save")

    params = {**_params(1), "email": ""}
    compiler = _compiler(tmp_path, agent, key)
    res = compiler.run(FakeDriver(app), params)
    assert res.verified and not res.compiled, res.reason
    assert "matched multiple cleared fields" in res.reason
    assert compiler.load_program() is None


def test_overwritten_clear_with_independent_cleared_notes_stops_before_save(
    tmp_path, app, key
):
    app.fields = set(FIELDS) | {"#notes"}

    def agent(driver: Any, params: dict[str, str]) -> None:
        driver.click("#new")
        driver.fill("#name", params["name"])
        driver.fill("#email", params["email"])
        driver.fill("#email", params["backup_email"])
        driver.fill("#notes", "")
        driver.fill("#member_id", params["member_id"])
        driver.submit("#save")

    params = {**_params(1), "email": "", "backup_email": "ops@example.org"}
    compiler = _compiler(tmp_path, agent, key)
    res = compiler.run(FakeDriver(app), params)
    assert res.outcome is AutoRunOutcome.STOPPED and res.submits == 0
    assert "overwritten" in res.reason and app.save_clicks == 0


def test_css_single_pass_unescape_catches_literal_backslash_id():
    from openadapt.auto_compile import _holds

    assert _holds(r"#saveROW\\42", r"ROW\42", record=True)


def test_adjacent_line_error_before_known_label_and_alias_expected_value(
    tmp_path, app, key
):
    class SavedLabelDriver(ApprovalPageDriver):
        def click(self, target: str) -> None:
            super().click(target)
            if target == "#new":
                self.screen = "New member\nSaved (required)"

    driver = SavedLabelDriver(app)
    driver.page_text = "Saved (required)"
    compiler = _compiler(tmp_path, StepAgent(), key)
    assert compiler.run(driver, _params(1)).compiled

    replay = SavedLabelDriver(app)
    replay.page_text = "Not\nSaved (required)"
    res = compiler.run(replay, _params(2))
    assert res.outcome is AutoRunOutcome.STOPPED and "reopened:error_text" in res.reason


def test_repair_mask_hides_status_new_and_name_hyphens():
    masked, tokens = mask_dom_for_repair(
        '<form><label>New <input name="---" aria-label="New"></label></form>', []
    )
    assert "New" not in masked and "---" not in masked
    assert {"New", "---"} <= set(tokens.values())


def test_reopen_url_malformed_ipv4_and_bracketed_host_redacted(tmp_path, app, key):
    class Tab:
        def close(self) -> None:
            pass

    class Page:
        class context:  # noqa: N801
            @staticmethod
            def new_page() -> Tab:
                return Tab()

    bad_ip = PlaywrightDriver(Page(), reopen_url="http://999.0.0.1/m/{member_id}")
    with pytest.raises(ValueError):
        bad_ip.check_reopen({"member_id": "SECRET-99"})

    bad_bracket = PlaywrightDriver(Page(), reopen_url="http://[{member_id}]/m")
    compiler = _compiler(tmp_path, StepAgent(), key)
    res = compiler.run(bad_bracket, {**_params(1), "member_id": "SECRET-99"})
    assert res.outcome is AutoRunOutcome.STOPPED and res.submits == 0
    assert "SECRET-99" not in res.reason and "SECRET-99" not in res.receipt.reason


def test_usage_stats_carry_the_outcome_and_no_values(tmp_path, app, key, usage):
    usage.share()
    compiler = _compiler(tmp_path, StepAgent(), key)
    assert compiler.run(FakeDriver(app), _params(1)).verified
    run = usage.props("wrap_run_completed")
    assert (run["wrap_path"], run["outcome"]) == ("auto_compile", "verified")
    assert run["reopen_checked"] is True
    sent = json.dumps(usage.sent)
    for private in ("Lovelace", "ada1@", "M-0001", "new-member", "members"):
        assert private not in sent
