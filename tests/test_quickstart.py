"""`openadapt quickstart`: three acts, plain and live output, honest numbers.

Act 3 on MockMed stops the runner mid-batch and restarts it; the fake engine
returns the restart's facts. ``act3="break"`` gives the fake OpenEMR's Act 3
(a referral that matches a chart) instead.

The story runs against a fake engine here, so these tests take milliseconds.
The fake returns whatever facts a test gives it, and the output must follow:
nothing the quickstart prints may be a constant standing in for a run. The
real run is covered by ``test_real_quickstart`` (opt in with
``OPENADAPT_REAL_QUICKSTART=1``) and the weekly quickstart-lifecycle job.
"""

from __future__ import annotations

import io
import json
import os
import shlex
import struct
import subprocess
import sys
import threading
import time
import zlib
from dataclasses import replace
from pathlib import Path
from typing import Optional

import pytest
from click.testing import CliRunner

from openadapt import cli
from openadapt.quickstart import next_steps, run_quickstart
from openadapt.quickstart.engine import (
    RUN_NOTES,
    BreakFacts,
    CatchFacts,
    DemoStep,
    RunFacts,
    SealFacts,
    SealPages,
    StepTicker,
    checked_word,
    demo_step_label,
)
from openadapt.quickstart.images import (
    ITERM2,
    KITTY,
    beside_image,
    detect_image_protocol,
    image_sequence,
)
from openadapt.quickstart.restart import NoteRun, RestartFacts
from openadapt.quickstart.scene import MOCKMED, OPENEMR
from openadapt.quickstart.screen_check import ScreenCheck
from openadapt.quickstart.story import NextSteps, Outcome, run_story
from openadapt.quickstart.view import (
    Marks,
    PlainView,
    RichView,
    make_view,
    more_lines,
    run_status,
)

SNAPSHOT = Path(__file__).parent / "snapshots" / "quickstart_plain.snapshot"

SCREEN_TEXT = "Possible duplicate: Rosa Delgado"

DEMO = [
    ("Click Open", 0.4),
    ("Click New Encounter", 0.7),
    ("Click Triage", 0.9),
    ("Click Note", 1.1),
    ('Type "Synthetic follow-up in two weeks"', 1.3),
    ("Click Save Encounter", 1.6),
]


def _png(path: Path, width: int = 64, height: int = 32) -> Path:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = b"".join(b"\x00" + b"\x80" * (width * 3) for _ in range(height))
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )
    return path


def _run(root: Path, index: int, **overrides) -> RunFacts:
    facts = RunFacts(
        index=index,
        note=RUN_NOTES[index - 1],
        run_dir=root / f"run-{index}",
        execution_outcome="VERIFIED",
        transaction_outcome="VERIFIED",
        checked=True,
        records=1,
        model_calls=0,
        cost_usd=0.0,
        effects_required=2,
        effects_confirmed=2,
        seconds=2.5 + index / 10,
        plain_label="Done and checked",
        check=_check(),
    )
    return replace(facts, **overrides)


def _check(**overrides) -> ScreenCheck:
    """A save checked on screen and in the reopened record, unless overridden."""

    check = ScreenCheck(
        checked_how="reopened",
        fields_intended=1,
        fields_read=1,
        fields_matched=1,
        left_edit_mode=True,
        error_shown=False,
        banner_only=False,
        reopened=True,
    )
    return replace(check, **overrides)


def _catch(root: Path, **overrides) -> CatchFacts:
    """The save that only looks fine, caught at the reopened record."""

    facts = CatchFacts(
        run_dir=root / "run-looks-fine",
        note=RUN_NOTES[1],
        execution_outcome="HALTED",
        transaction_outcome="RECONCILIATION_REQUIRED",
        check=_check(checked_how="unchecked", fields_read=0, fields_matched=0),
        escalated=True,
        model_calls=0,
        seconds=2.9,
        screen_showed_note=True,
        screen_said_saved=True,
    )
    return replace(facts, **overrides)


def _broken(root: Path, **overrides) -> BreakFacts:
    facts = BreakFacts(
        run_dir=root / "run-broken",
        fault="possible duplicate",
        execution_outcome="HALTED",
        transaction_outcome="RECONCILIATION_REQUIRED",
        screen_showed_success=False,
        screen_text=SCREEN_TEXT,
        screenshot=None,
        new_records=0,
        effects_required=2,
        effects_refuted=0,
        halt_reason="duplicate check listed a match",
        model_calls=0,
        seconds=7.7,
        stop_attributed=True,
    )
    return replace(facts, **overrides)


def _note(root: Path, index: int, folder: str, **overrides) -> NoteRun:
    run = NoteRun(
        index=index,
        note=RUN_NOTES[index + 1],
        run_dir=root / "restart" / folder,
        execution_outcome="VERIFIED",
        transaction_outcome="VERIFIED",
        checked=True,
        skipped=False,
        ledger_outcome="VERIFIED",
        actions=6,
        model_calls=0,
        seconds=3.0 + index / 10,
    )
    return replace(run, **overrides)


def _restart(root: Path, **overrides) -> RestartFacts:
    """A restart that went as planned, unless ``overrides`` say otherwise."""

    facts = RestartFacts(
        notes=list(RUN_NOTES[2:4]),
        ledger=root / "restart" / "ledger" / "writes.sqlite",
        before=[_note(root, 1, "note-1")],
        killed=True,
        signal="SIGKILL",
        after=[
            _note(
                root,
                1,
                "note-1-restart",
                execution_outcome="HALTED",
                transaction_outcome="REJECTED_POLICY",
                checked=False,
                skipped=True,
                actions=0,
                seconds=0.4,
            ),
            _note(root, 2, "note-2-restart"),
        ],
        copies=[1, 1],
        seconds=9.0,
    )
    return replace(facts, **overrides)


class FakeEngine:
    """Stands in for the browser and the engine; returns the facts it's given."""

    def __init__(
        self,
        root: Path,
        *,
        visible: bool = False,
        runs: Optional[dict[int, dict]] = None,
        broken: Optional[dict] = None,
        restart: Optional[dict] = None,
        catch: Optional[dict] = None,
        act3: str = "restart",
        program_steps: int = 6,
        seal: Optional[SealFacts] = SealFacts("seal-ed25519-0123456789abcdef", 5),
        page: bool = True,
        demo=DEMO,
        note_param: bool = True,
        parallel: int = 5,
        **_ignored,
    ) -> None:
        self._note_param = note_param
        self._parallel = parallel
        self.root = root
        self.visible = visible
        self._runs = runs or {}
        self._broken = broken or {}
        self._restart = restart or {}
        self._catch = catch or {}
        if act3 == "break":
            # OpenEMR's Act 3: the story finds no restart and runs break_it.
            self.scene = OPENEMR
            self.crash_restart = None
            self.prepare_restart = None
            self.looks_fine = None
        else:
            self.scene = MOCKMED
        self._program_steps = program_steps
        self._seal = seal
        self._page = page
        self._demo = demo
        self.calls: list[str] = []

    def __enter__(self):
        self.calls.append("enter")
        return self

    def __exit__(self, *exc):
        self.calls.append("exit")

    def record(self, on_step):
        self.calls.append("record")
        steps = [DemoStep(label, at) for label, at in self._demo]
        for step in steps:
            on_step(step)
        return steps

    def compile(self):
        self.calls.append("compile")
        return self._program_steps

    @property
    def program_name(self):
        return "local-quickstart"

    def readback_fields(self):
        return [("Note", None, "note")]

    def looks_fine(self):
        self.calls.append("looks fine")
        return _catch(self.root, **self._catch)

    def note_param(self):
        return self._note_param

    def start_workers(self):
        self.calls.append("start workers")

    @property
    def parallel(self):
        return self._parallel

    def run_all(self, notes, on_finish):
        for index, _note in enumerate(notes, start=1):
            self.calls.append(f"run {index}")
            on_finish(_run(self.root, index, **self._runs.get(index, {})))

    def before_prompt(self):
        self.calls.append("before prompt")

    def prepare_restart(self):
        self.calls.append("prepare restart")

    def crash_restart(self):
        self.calls.append("restart")
        return _restart(self.root, **self._restart)

    def break_it(self):
        self.calls.append("break")
        broken = dict(self._broken)
        self._screen = broken.pop("screen_text", SCREEN_TEXT)
        return _broken(self.root, **broken)

    def read_screen(self, broken):
        return self._screen

    def seal(self, runs):
        self.calls.append("seal")
        if self._seal is None:
            return None
        return SealFacts(self._seal.key_id, sum(1 for run in runs if run.checked))

    def seal_pages(self, runs, command=None):
        self.calls.append("seal pages")
        self.seal_command = command(self.root / "run-1") if command else None
        first = next((run for run in runs if run.checked), None)
        return SealPages(verified=first.run_dir / "seal.html" if first else None)

    def write_page(self, first, broken):
        self.calls.append("page")
        return self.root / "index.html" if self._page else None


def _clock(step: float = 0.5):
    now = [0.0]

    def tick() -> float:
        now[0] += step
        return now[0]

    return tick


def _steps(outcome: Outcome) -> NextSteps:
    return next_steps(cli._hint, cli._shell_quote, True)(outcome)


def _plain(engine, **kwargs) -> tuple[str, Outcome]:
    stream = io.StringIO()
    outcome = run_story(
        engine,
        PlainView(stream, scene=engine.scene),
        next_steps=_steps,
        clock=_clock(),
        **kwargs,
    )
    return stream.getvalue(), outcome


@pytest.fixture()
def root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "prefix", "/opt/openadapt-env")
    return tmp_path / "openadapt-quickstart"


# ---------------------------------------------------------------------------
# Plain output (not a terminal)
# ---------------------------------------------------------------------------


def test_plain_output_matches_the_snapshot(root):
    output, _ = _plain(FakeEngine(root))
    if os.environ.get("UPDATE_SNAPSHOTS") == "1":
        SNAPSHOT.parent.mkdir(exist_ok=True)
        SNAPSHOT.write_text(output, encoding="utf-8")
    assert output == SNAPSHOT.read_text(encoding="utf-8")


def test_plain_output_runs_the_three_acts_in_order(root):
    engine = FakeEngine(root)
    output, _ = _plain(engine)
    # Signing runs on a thread during Act 3, after the five runs.
    assert [call for call in engine.calls if call != "seal"] == [
        "enter",
        "start workers",
        "prepare restart",
        "record",
        "compile",
        *(f"run {index}" for index in range(1, 6)),
        "looks fine",
        "restart",
        "exit",
        "seal pages",
    ]
    assert engine.calls.index("seal") > engine.calls.index("run 5")
    steps = [output.index(f"\n[{n}/6] ") for n in (1, 2, 3, 4, 5, 6)]
    assert steps == sorted(steps)
    assert "\x1b[" not in output


def test_plain_output_has_no_internal_vocabulary(root):
    output, _ = _plain(FakeEngine(root))
    for term in (
        "persistence boundary",
        "effect contract",
        "Seal Oracle",
        "metering",
        "billable",
        "success rail",
        "RECONCILIATION_REQUIRED",
        "REJECTED_POLICY",
        "HALTED",
        # VERIFIED, STOPPED and SKIPPED are the verdict words a receipt shows;
        # the quickstart uses them on purpose. The database is not the check.
        "database",
        "system of record",
        "tier",
        "fixture",
    ):
        assert term not in output, term


def test_verbose_adds_the_engine_detail(root):
    output, _ = _plain(FakeEngine(root), verbose=True)
    assert f"ledger {root / 'restart' / 'ledger' / 'writes.sqlite'}" in output
    assert (
        "restart, note 1: execution HALTED, transaction REJECTED_POLICY, "
        "idempotent replay True, ledger outcome VERIFIED, 0 actions" in output
    )
    assert str(root / "run-1" / "REPORT.md") in output
    assert str(root / "restart" / "note-2-restart" / "REPORT.md") in output


def test_verbose_adds_openemrs_stop_detail(root):
    output, _ = _plain(FakeEngine(root, act3="break"), verbose=True)
    assert "transaction RECONCILIATION_REQUIRED" in output
    assert "engine: duplicate check listed a match" in output


def test_finale_has_one_next_step_and_the_rest_behind_more(root):
    output, _ = _plain(FakeEngine(root))
    finale = output[output.index("\nYour receipt: ") + 1 :].rstrip("\n").splitlines()
    assert len(finale) <= 16, finale
    at = finale.index("Next: Give your agent this task as a tool")
    assert finale[at + 1] == ("  claude mcp add openadapt -- openadapt agent serve")
    assert sum(1 for line in finale if line.startswith("Next: ")) == 1
    assert (
        "  Your own app: openadapt record --backend web --url "
        "https://your-app.example --out my-task" in finale
    )
    assert (
        '  Playwright/CUA drop-in: with checked_write("verify.yaml", values): ...'
        "  # from openadapt_verify" in finale
    )
    assert "More next steps: openadapt quickstart --more" in finale
    assert sum(1 for line in finale if line.startswith("Done in ")) == 1


def test_more_lists_every_other_next_step(root):
    steps = _steps(Outcome(root=root, seal=SealFacts("k", 1)))
    lines = more_lines(steps, root, root / "run-1" / "seal.html")
    assert lines[0] == (
        "Give your agent this task as a tool (Claude Code): claude mcp add "
        "openadapt -- openadapt agent serve"
    )
    joined = "\n".join(lines)
    assert "Try it on your own app: openadapt record --backend web" in joined
    assert 'checked_write("verify.yaml", values)' in joined
    assert "Check every receipt again: openadapt verify openadapt-quickstart" in joined
    assert "Open your receipt (offline): openadapt-quickstart/run-1/seal.html" in joined
    assert "https://openadapt.ai/receipts" in joined


def test_quickstart_more_prints_and_runs_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "prefix", "/opt/openadapt-env")
    monkeypatch.setattr(
        "openadapt.quickstart.run_quickstart",
        lambda *a, **k: pytest.fail("--more ran the quickstart"),
    )
    with CliRunner().isolated_filesystem(temp_dir=tmp_path):
        (Path("openadapt-quickstart") / "run-1").mkdir(parents=True)
        Path("openadapt-quickstart/run-1/seal.json").write_text("{}")
        Path("openadapt-quickstart/run-1/seal.html").write_text("")
        result = CliRunner().invoke(cli.main, ["quickstart", "--more"])
    assert result.exit_code == 0, result.output
    assert "claude mcp add openadapt --" in result.output
    assert "openadapt verify openadapt-quickstart" in result.output
    assert "openadapt-quickstart/run-1/seal.html" in result.output


def test_no_restart_skips_act_three(root):
    engine = FakeEngine(root)
    output, outcome = _plain(engine, last_act=False)
    assert "restart" not in engine.calls
    assert "prepare restart" not in engine.calls
    assert outcome.restart is None and outcome.broken is None
    assert "[5/5]" not in output
    assert "Your receipt: " in output


# ---------------------------------------------------------------------------
# Every number comes from the runs
# ---------------------------------------------------------------------------


def test_numbers_follow_the_runs(root):
    engine = FakeEngine(
        root,
        program_steps=9,
        runs={
            2: {"model_calls": 3, "cost_usd": 0.04, "seconds": 11.25},
            4: {
                "checked": False,
                "execution_outcome": "HALTED",
                "transaction_outcome": "HALTED_BEFORE_EFFECT",
                "plain_label": "Stopped before saving",
            },
        },
        demo=[("Click Go", 0.25), ('Type "x"', 3.75)],
    )
    output, outcome = _plain(engine)

    assert "Compile a program · 9 steps, in openadapt-quickstart/bundle" in output
    assert "Click Go" in output and "3.8s" in output
    assert "11.2s" in output  # run 2's own time
    assert "■ Stopped before saving" in output
    assert "4 of 5 VERIFIED · 3 model calls · $0.04" in output
    assert "5 of 5" not in output
    assert "0 AI calls" not in output
    # The four checked runs.
    assert "key seal-ed25519-0123456789abcdef · 4 reports signed" in output
    assert "■ 4 of 5 VERIFIED" in output
    assert "4 of 5 runs · 3 model calls · $0.04 · " in output
    # A run that didn't check out replaces the next step with its report.
    assert "Next: A run didn't check out. Read its report" in output
    assert "  openadapt-quickstart/run-4/REPORT.md" in output
    assert "claude mcp add" not in output
    assert outcome.checked == 4


def test_a_repeated_run_says_so(root):
    output, _ = _plain(FakeEngine(root, runs={3: {"repeated": True}}))
    assert "✓ VERIFIED (on a second try)" in output
    assert output.count("second try") == 1


def test_act_three_shows_the_stop_the_skip_and_one_save_per_note(root):
    output, outcome = _plain(FakeEngine(root))
    act = output[output.index("[6/6] ") :]
    assert act.startswith("[6/6] Kill the runner mid-batch, then restart it\n")
    lines = [line.strip() for line in act.splitlines()]
    at = lines.index("■ Runner killed with SIGKILL after note 1, before note 2")
    assert lines[at - 1].startswith("1/2  Refer to physical therapy")
    assert lines[at - 1].endswith("✓ VERIFIED  3.1s")
    assert lines[at + 1] == "After restart:"
    assert "· SKIPPED: logged as saved before the kill  0.4s" in lines[at + 2]
    assert lines[at + 3].startswith("2/2  Repeat labs before next visit")
    assert lines[at + 4] == ("Reopened the records: each note appears once")
    assert "Reopened the records: each note appears once" in output
    assert outcome.restart is not None and outcome.restart.held
    assert "Next: Give your agent this task as a tool" in output


@pytest.mark.parametrize(
    ("overrides", "shown"),
    [
        ({"copies": [2, 1]}, "note 1: 2 encounters, note 2: 1 encounter"),
        ({"copies": [None, 1]}, "Reopened the records: the chart couldn't be read"),
        ({"killed": False}, "✗ The runner was still running; it was not stopped"),
        ({"before": []}, "killed with SIGKILL before any note, before note 1"),
    ],
)
def test_a_restart_that_went_another_way_says_what_happened(root, overrides, shown):
    output, outcome = _plain(FakeEngine(root, restart=overrides))
    assert shown in output
    assert "sent no save for note 1 and saved note 2" not in output
    assert "didn't go as expected" in output
    assert "Next: The restart didn't go as expected. Read its reports" in output
    assert "claude mcp add" not in output
    assert outcome.restart is not None and not outcome.restart.held


def test_an_error_after_the_stop_is_shown_and_fails_the_act(root):
    output, outcome = _plain(
        FakeEngine(
            root,
            restart={"after": [], "restart_error": "RuntimeError: gate refused"},
        )
    )
    assert "The restart stopped with an error (RuntimeError: gate refused)" in output
    assert "Next: The restart didn't go as expected. Read its reports" in output
    assert outcome.restart is not None and not outcome.restart.held


def test_a_restart_that_did_not_hold_fails_the_command(monkeypatch, tmp_path):
    def fake(root, **kwargs):
        outcome = Outcome(root=root)
        outcome.runs = [_run(root, 1)]
        outcome.restart = _restart(root, copies=[2, 1])
        return outcome

    monkeypatch.setattr("openadapt.quickstart.run_quickstart", fake)
    monkeypatch.setattr("openadapt.cli._flow_runs_quickstart", lambda: True)
    with CliRunner().isolated_filesystem(temp_dir=tmp_path):
        result = CliRunner().invoke(cli.main, ["quickstart", "--out", "qs"])
    assert result.exit_code == 1


def test_a_note_two_the_restart_skipped_is_not_a_success(root):
    facts = _restart(root)
    second = replace(facts.after[1], skipped=True, checked=False, actions=0)
    output, _ = _plain(
        FakeEngine(root, restart={"after": [facts.after[0], second], "copies": [1, 0]})
    )
    assert "note 2: 0 encounters" in output
    assert "sent no save for note 1 and saved note 2" not in output


def test_a_restart_that_could_not_start_is_skipped_not_failed(root):
    output, _ = _plain(
        FakeEngine(root, restart={"error": "the second runner process didn't start"})
    )
    assert "Skipped this part: the second runner process didn't start." in output
    assert "Restarted with the same ledger" not in output
    assert "Next: Give your agent this task as a tool" in output


def test_openemrs_summary_line_appears_only_when_the_run_showed_it(root):
    shown, _ = _plain(FakeEngine(root, act3="break"))
    assert "Replaying those clicks would have saved a possible duplicate." in shown
    assert "■ Stopped before saving: possible duplicate" in shown

    landed, _ = _plain(FakeEngine(root, act3="break", broken={"new_records": 1}))
    assert "would have saved a possible duplicate" not in landed
    assert "1 new chart" in landed

    missed, _ = _plain(
        FakeEngine(root, act3="break", broken={"execution_outcome": "VERIFIED"})
    )
    assert "Stopped before saving" not in missed
    assert "did not stop" in missed


def test_a_stop_the_check_did_not_cause_is_not_the_demonstration(root):
    # Codex review on #1431: a halt for another reason (here a readiness halt
    # before the save, nothing read off the screen) must not read as this
    # act's check stopping it.
    output, _ = _plain(
        FakeEngine(
            root,
            act3="break",
            broken={
                "screen_text": None,
                "stop_attributed": False,
                "transaction_outcome": "HALTED_BEFORE_EFFECT",
                "halt_reason": "readiness: the page never settled before step_000",
            },
        )
    )
    assert "duplicate check found an existing chart" not in output
    assert "listing a matching chart" not in output, "the screen was never observed"
    assert "Stopped before saving" not in output
    assert "not at the check this act sets off" in output


def test_an_engine_without_run_inputs_does_not_claim_new_notes(root):
    output, _ = _plain(FakeEngine(root, note_param=False))
    # Act 3's batch always gives each run its note; Act 2 is what this checks.
    assert "new notes" not in output[: output.index("[5/6]")]
    assert "[4/6] Run it 5 times · all at once" in output


@pytest.mark.parametrize(
    ("parallel", "subtitle"),
    [(5, "all at once"), (3, "3 at a time"), (1, "new notes\n")],
)
def test_act_two_says_how_many_run_at_once(root, parallel, subtitle):
    output, _ = _plain(FakeEngine(root, parallel=parallel))
    assert subtitle in output


def test_no_seal_means_no_seal_line_and_no_verify_command(root):
    engine = FakeEngine(root, seal=None)
    output, _ = _plain(engine)
    assert "Seal" not in output
    assert "seal verify" not in output
    assert "seal pages" not in engine.calls


def test_the_finale_names_the_persons_own_seal_then_the_real_ones(root):
    engine = FakeEngine(root)
    opened = []
    output, outcome = _plain(engine, open_page=lambda page: opened.append(page) or True)
    finale = output[output.index("\nYour receipt: ") + 1 :].splitlines()
    at = finale.index("  Open it: openadapt-quickstart/run-1/seal.html")
    assert finale[at + 1] == (
        "    opened in your browser; it checks the signature in your browser, "
        "offline; nothing is uploaded"
    )
    assert (
        finale[at + 2]
        == "  Example receipts from OpenEMR runs: https://openadapt.ai/receipts"
    )
    # The person's own Seal opens; the side-by-side page does not.
    assert opened == [root / "run-1" / "seal.html"]
    assert outcome.seal_page_opened
    assert "side by side" not in output
    # The page's own command checks that run folder.
    assert engine.seal_command == "openadapt verify openadapt-quickstart/run-1"


def test_a_seal_page_that_fails_leaves_the_seal_and_no_page_line(root):
    class NoPages(FakeEngine):
        def seal_pages(self, runs, command=None):
            raise RuntimeError("no viewer")

    output, outcome = _plain(NoPages(root), open_page=lambda page: True)
    assert "Open it" not in output
    # The runs' Seals were written, so they count without a page.
    assert "key seal-ed25519-0123456789abcdef · 5 reports signed" in output
    assert not outcome.seal_page_opened


def test_quickstart_exit_code_follows_the_runs(monkeypatch, tmp_path):
    def fake(root, **kwargs):
        outcome = Outcome(root=root)
        outcome.runs = [_run(root, 1), _run(root, 2, checked=False)]
        return outcome

    monkeypatch.setattr("openadapt.quickstart.run_quickstart", fake)
    monkeypatch.setattr("openadapt.cli._flow_runs_quickstart", lambda: True)
    with CliRunner().isolated_filesystem(temp_dir=tmp_path):
        result = CliRunner().invoke(cli.main, ["quickstart", "--out", "qs"])
    assert result.exit_code == 1


# ---------------------------------------------------------------------------
# Interactive prompt
# ---------------------------------------------------------------------------


def test_no_prompt_without_a_terminal(root, monkeypatch):
    monkeypatch.setattr(
        "builtins.input", lambda *a: pytest.fail("prompted without a terminal")
    )
    monkeypatch.setattr("openadapt.quickstart.engine.FlowEngine", FakeEngine)
    monkeypatch.setattr("openadapt.quickstart.engine.display_available", lambda: False)
    stream = io.StringIO()
    run_quickstart(
        root, visible=False, last_act=True, verbose=False, steps=_steps, stream=stream
    )
    assert "Press Enter" not in stream.getvalue()
    assert "[6/6] Kill the runner mid-batch, then restart it" in stream.getvalue()


def test_a_terminal_gets_the_prompt_and_waiting_is_not_counted(root, monkeypatch):
    asked = []

    def enter(*args):
        asked.append(True)
        time.sleep(0.01)
        return ""

    monkeypatch.setattr("builtins.input", enter)
    clock_values = iter([0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 105.0, 106.0])
    stream = io.StringIO()
    outcome = run_story(
        FakeEngine(root),
        PlainView(stream),
        next_steps=_steps,
        interactive=True,
        clock=lambda: next(clock_values),
    )
    assert asked == [True]
    assert "Press Enter to start the batch" in stream.getvalue()
    # 106 s elapsed, 100 s of it waiting at the prompt.
    assert outcome.total_seconds == pytest.approx(6.0)


@pytest.mark.parametrize(
    ("environ", "platform", "tty", "shown"),
    [
        ({}, "darwin", True, True),
        ({}, "linux", True, False),
        ({"DISPLAY": ":0"}, "linux", True, True),
        ({"SSH_CONNECTION": "x"}, "darwin", True, False),
        ({}, "darwin", False, False),
    ],
)
def test_display_available_needs_no_engine(environ, platform, tty, shown):
    from openadapt.quickstart.engine import display_available

    assert (
        display_available(platform=platform, environ=environ, isatty=lambda: tty)
        is shown
    )


@pytest.mark.parametrize(
    ("visible", "platform", "environ", "opened"),
    [
        (True, "darwin", {"__CFBundleIdentifier": "com.apple.Terminal"}, True),
        (False, "darwin", {"__CFBundleIdentifier": "com.apple.Terminal"}, False),
        (True, "linux", {"__CFBundleIdentifier": "com.apple.Terminal"}, False),
        (True, "darwin", {}, False),
    ],
)
def test_focus_returns_to_the_terminal_before_the_prompt(
    visible, platform, environ, opened
):
    from openadapt.quickstart.engine import return_focus_to_terminal

    calls = []
    assert (
        return_focus_to_terminal(
            visible=visible,
            platform=platform,
            environ=environ,
            run=lambda argv, **kw: calls.append(argv),
        )
        is opened
    )
    assert calls == ([["open", "-b", "com.apple.Terminal"]] if opened else [])


def test_end_of_input_at_the_prompt_continues(root, monkeypatch):
    def eof(*args):
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    output = io.StringIO()
    outcome = run_story(
        FakeEngine(root), PlainView(output), next_steps=_steps, interactive=True
    )
    assert outcome.restart is not None


# ---------------------------------------------------------------------------
# Choosing a view
# ---------------------------------------------------------------------------


class _Terminal(io.StringIO):
    encoding = "utf-8"

    def isatty(self) -> bool:
        return True


@pytest.mark.parametrize(
    ("stream", "environ", "plain"),
    [
        (io.StringIO(), {}, True),
        (_Terminal(), {}, False),
        (_Terminal(), {"NO_COLOR": "1"}, True),
        (_Terminal(), {"NO_COLOR": ""}, False),
        (_Terminal(), {"TERM": "dumb"}, True),
    ],
)
def test_plain_lines_off_a_terminal_or_without_color(stream, environ, plain):
    view = make_view(stream, environ=environ)
    assert isinstance(view, PlainView) is plain


def test_terminals_without_unicode_get_ascii_marks(root):
    stream = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    view = PlainView(stream)
    assert (view.marks.ok, view.marks.stop) == ("OK", "STOP")
    assert Marks("utf-8").ok == "✓"


# ---------------------------------------------------------------------------
# Live terminal view
# ---------------------------------------------------------------------------


def _rich(root, environ, width: int = 110, **engine_kwargs) -> str:
    stream = _Terminal()
    engine = FakeEngine(root, **engine_kwargs)
    view = RichView(
        stream, environ=environ, width=width, animate=False, scene=engine.scene
    )
    run_story(
        engine,
        view,
        next_steps=_steps,
        clock=_clock(),
    )
    return stream.getvalue()


def _visible(text: str) -> str:
    """Terminal output without color or hyperlink escapes."""

    import re

    text = re.sub(r"\x1b\]8;[^\x1b]*\x1b\\", "", text)
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def test_an_unreadable_saved_report_is_never_done_and_checked(tmp_path, monkeypatch):
    """The engine settles the run VERIFIED, but its saved report can't be read."""

    from types import SimpleNamespace

    import openadapt_flow.report

    from openadapt.quickstart import engine as engine_module
    from openadapt.quickstart import screen_check

    counts = SimpleNamespace(effect=1)
    report = SimpleNamespace(
        execution_outcome="VERIFIED",
        transaction_outcome="VERIFIED",
        model_calls=0,
        outcome_envelope=SimpleNamespace(
            required_contracts=counts, passed_contracts=counts
        ),
    )
    monkeypatch.setattr(screen_check, "run_checked", lambda **_kw: report)
    monkeypatch.setattr(screen_check, "read_report", lambda _run_dir: {})
    monkeypatch.setattr(openadapt_flow.report, "render_run_report", lambda _d: None)
    monkeypatch.setattr(engine_module, "_write_run_summary", lambda *_a: None)
    run = engine_module.run_program(
        base_url="http://127.0.0.1:1",
        workflow=SimpleNamespace(params={}),
        bundle_dir=tmp_path / "bundle",
        run_dir=tmp_path / "run-1",
        index=1,
        note="a note",
        visible=False,
    )
    assert run.checked is False
    assert run.plain_label == "Done and checked"  # the engine's own label
    plain = run_status(run, Marks("utf-8"))
    assert plain.startswith("■ ") and "Done and checked" not in plain
    assert "could not be confirmed" in plain
    rich = _visible(RichView(_Terminal(), environ={}, animate=False)._run_text(run))
    assert "Done and checked" not in rich and "could not be confirmed" in rich


def test_terminal_finale_is_short_with_every_optional_line(root, monkeypatch):
    stream = _Terminal()
    outcome = Outcome(root=root, seal=SealFacts("seal-ed25519-0", 5))
    outcome.runs = [_run(root, index) for index in range(1, 6)]
    steps = NextSteps(
        verify="openadapt seal verify qs",
        record="openadapt record --backend web --url https://your-app.example --out my-task",
        agent="openadapt agent serve",
        keep="uv tool install --python 3.12 openadapt",
        shadow="Your shell's openadapt is 1.5.1 at /opt/x; the commands above use uvx.",
    )
    RichView(stream, environ={}, width=110, animate=False).finale(outcome, steps)
    lines = [line for line in _visible(stream.getvalue()).splitlines() if line.strip()]
    assert len(lines) <= 22, lines
    assert lines[-1].startswith("Your shell's openadapt is 1.5.1")
    assert "uv tool install" not in "\n".join(lines)


def test_terminal_view_tells_the_story_with_boxes_and_one_next_step(root):
    output = _rich(root, {"TERM_PROGRAM": "Apple_Terminal"})
    text = _visible(output)
    assert "\x1b[" in output
    assert "✓  Clinic app ready" in text
    assert "Open › New Encounter › Triage › Note" in text
    assert "─  VERIFIED  ─" not in text  # rows, not a card
    assert "✓ VERIFIED" in text
    assert "form closed · no error shown" in text
    assert "Reopened the record" in text
    assert '✓ Note "Follow-up in two weeks"' in text
    assert "Run it against a faulty server" in text
    assert "✗ Note: typed value not found" in text
    assert "■ STOPPED: a person needs to check the record" in text
    assert "Kill the runner mid-batch, then restart it" in text
    assert "■ Runner killed with SIGKILL after note 1, before note 2" in text
    assert "SKIPPED: logged as saved before the kill" in text
    assert "Reopened the records: each note appears once" in text
    assert "database" not in text
    assert "─ The screen" not in text
    assert "◆ Your receipt" in text and "●─●─●─●─●─◆" in text
    assert "claude mcp add openadapt -- openadapt agent serve" in text
    assert text.count("Next  ") == 1
    assert "Your own app: openadapt record --backend web" in text
    assert 'Playwright/CUA drop-in: with checked_write("verify.yaml", values)' in text
    assert "\x1b]1337;" not in output and "\x1b_G" not in output


def test_terminal_view_links_the_seal_page(root):
    # A terminal with OSC 8 hyperlinks gets a link that shows the short path.
    output = _rich(root, {"TERM_PROGRAM": "WezTerm"})
    uri = (root / "run-1" / "seal.html").resolve().as_uri()
    assert "\x1b]8;id=" in output and uri in output
    assert "https://openadapt.ai/receipts" in output


@pytest.mark.parametrize("width", [60, 110])
def test_terminal_without_hyperlinks_prints_the_whole_file_address(root, width):
    """Terminal.app makes plain file:// addresses clickable, not OSC 8 links."""

    output = _rich(root, {"TERM_PROGRAM": "Apple_Terminal"}, width=width)
    uri = (root / "run-1" / "seal.html").resolve().as_uri()
    assert "\x1b]8;" not in output
    # On one line, never broken, so the whole address is one link.
    assert any(uri in line for line in _visible(output).splitlines())


def test_narrow_terminal_stacks_and_never_boxes_a_wrapped_command(root):
    # At width=60 the shortened command fits on one line inside the box, so
    # only the long file:// link overflows unboxed.
    output_60 = _visible(_rich(root, {}, width=60))
    wide_60 = [line for line in output_60.splitlines() if len(line) > 60]
    seal = (root / "run-1" / "seal.html").resolve().as_uri()
    assert wide_60 == [f"Open it  {seal}"]
    assert "│  claude mcp add openadapt -- openadapt agent serve  │" in output_60

    # When the terminal is narrower than the boxed command, it drops the box
    # and leaves the command on one unboxed line so copy-paste carries no borders.
    output_50 = _visible(_rich(root, {}, width=50))
    assert "› claude mcp add openadapt -- openadapt agent serve" in output_50


def test_a_terminal_animates_and_a_recording_does_not(root):
    assert RichView(_Terminal(), environ={}).animate is True
    assert RichView(io.StringIO(), environ={}).animate is False


def test_the_seal_card_reads_the_runs_receipt(root):
    run = root / "run-1"
    run.mkdir(parents=True)
    (run / "receipt.json").write_text(json.dumps(RECEIPT))
    (run / "seal.json").write_text(json.dumps(SEAL))
    plain, _ = _plain(FakeEngine(root))
    assert "Your receipt: VERIFIED" in plain
    assert "6 of 6 steps · 2 of 2 save checks · 0 model calls" in plain
    assert "ed25519 over report sha256 6dd4a7f2d1ea" in plain
    text = _visible(_rich(root, {}))
    assert "6 of 6 steps · 2 of 2 save checks · 0 model calls" in text


RECEIPT = {
    "schema_version": "openadapt.run-receipt/v2",
    "outcome": "VERIFIED",
    "transaction_outcome": "VERIFIED",
    "steps_ok": 6,
    "steps_total": 6,
    "effects_confirmed": 2,
    "effects_required": 2,
    "postconditions_confirmed": 9,
    "postconditions_required": 9,
    "model_calls": 0,
    "bundle_digest": "b025b630b5faedffc6f96cd630e140a61751ff2233c0d654b6ce7d55ec11e736",
    "receipt_digest": "1905fc77e1ea45c1bcdd62173cd7270ef987eb420f7cf81e3ee187fda54dbb24",
}
SEAL = {
    "schema": "openadapt.local-seal/v1",
    "algorithm": "ed25519",
    "issuer": "local",
    "key_id": "seal-ed25519-accd03a9246d29bb",
    "public_key": "JpfLXYLyY0CVqHz4tHY8eTyC9e7ggpoxLPq6ITgDeHU=",
    "outcome": "VERIFIED",
    "run_id": "run-1",
    "subject_kind": "run-report",
    "subject_sha256": "6dd4a7f2d1ea7954acbcf199cc83f9e7102f941eb8003df34043242186bf0d92",
    "issued_at": "2026-11-19T01:45:03Z",
    "signature": "8/w6JW9Juu4nKcCAowDP3y8trO9Ryf/Ucb4n5hHF1CwmuHeU2+stUmygDiylvgtRWurorcOVAdz6qEjvswr+CQ==",
}


@pytest.mark.parametrize(
    ("protocol", "marker"),
    [
        ("iterm2", "\x1b]1337;File=inline=1;"),
        ("kitty", "\x1b_Ga=T,f=100"),
    ],
)
def test_terminal_view_draws_the_screenshot_where_supported(root, protocol, marker):
    root.mkdir()
    shot = _png(root / "shot.png", 1280, 800)
    environ = {"OPENADAPT_INLINE_IMAGES": protocol}
    output = _rich(root, environ, act3="break", broken={"screenshot": shot})
    assert marker in output
    # The text boxes come first in every terminal; the screenshot is extra.
    visible = _visible(output)
    assert "╭─ The screen" in visible and "OpenEMR's record" in visible
    assert visible.index("╭─ The screen") < visible.index("The screen's screenshot")


@pytest.mark.parametrize(
    "environ",
    [
        {"TERM_PROGRAM": "Apple_Terminal"},
        {"TERM_PROGRAM": "WezTerm"},
        {"TERM_PROGRAM": "iTerm.app"},
        {"TERM_PROGRAM": "ghostty"},
    ],
)
def test_terminal_view_shows_the_screen_as_text_without_a_confirmed_protocol(
    root, environ
):
    """No image is drawn on an environment guess: a stand-in stream is never
    asked, so every terminal gets the text boxes and no reserved rows."""

    root.mkdir()
    shot = _png(root / "shot.png", 1280, 800)
    output = _rich(root, environ, act3="break", broken={"screenshot": shot})
    assert "\x1b]1337;" not in output and "\x1b_G" not in output
    visible = _visible(output)
    assert "╭─ The screen" in visible and "OpenEMR's record" in visible
    assert "The screen's screenshot" not in visible


def test_terminal_view_falls_back_when_the_screenshot_is_missing(root):
    output = _rich(
        root, {"TERM_PROGRAM": "iTerm.app"}, act3="break", broken={"screenshot": None}
    )
    assert "\x1b]1337;" not in output
    assert "╭─ The screen" in _visible(output)


def test_engine_plaintext_notices_collapse_to_one_line(root, monkeypatch):
    err = io.StringIO()
    monkeypatch.setattr(sys, "stderr", err)
    stream = io.StringIO()
    view = PlainView(stream)

    class Noisy(FakeEngine):
        def compile(self):
            print(
                "WARNING: writing a compiled bundle in plaintext at /x/bundle: it "
                "can't be encrypted yet",
                file=sys.stderr,
            )
            print("something else", file=sys.stderr)
            return super().compile()

    with view.collect_notices():
        run_story(Noisy(root), view, next_steps=_steps, clock=_clock())
    assert err.getvalue() == "something else\n"
    assert (
        "The recording, program and run reports in openadapt-quickstart are "
        "unencrypted (synthetic data only)" in stream.getvalue()
    )


def test_the_new_key_notice_is_held_for_the_finale(root, monkeypatch, tmp_path):
    from openadapt_flow import at_rest

    monkeypatch.delenv("OPENADAPT_FLOW_PLAINTEXT_AT_REST", raising=False)
    monkeypatch.setenv("OPENADAPT_FLOW_AT_REST_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENADAPT_FLOW_KEY_STORE", "file")
    err = io.StringIO()
    monkeypatch.setattr(sys, "stderr", err)
    stream = io.StringIO()
    view = PlainView(stream)
    with view.collect_notices():
        # Created before the story starts, so workers find it.
        assert at_rest.local_key_path().exists()
        run_story(FakeEngine(root), view, next_steps=_steps, clock=_clock())
    assert err.getvalue() == ""
    # The local passphrase and the device key new runs are wrapped to.
    assert "Created a local encryption key at " in stream.getvalue()
    assert str(at_rest.local_key_path()) in stream.getvalue()
    device_key_path = getattr(at_rest, "device_key_path", None)
    if device_key_path is not None:  # Flow with the key hierarchy
        assert str(device_key_path()) in stream.getvalue()


def test_no_key_is_created_under_the_opt_out(root, monkeypatch, tmp_path):
    from openadapt_flow import at_rest

    monkeypatch.setenv("OPENADAPT_FLOW_AT_REST_HOME", str(tmp_path / "home"))
    stream = io.StringIO()
    view = PlainView(stream)
    with view.collect_notices():
        run_story(FakeEngine(root), view, next_steps=_steps, clock=_clock())
    assert not at_rest.local_key_path().exists()
    assert "encryption key" not in stream.getvalue()


# ---------------------------------------------------------------------------
# Image protocol detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("environ", "isatty", "expected"),
    [
        ({"TERM_PROGRAM": "iTerm.app"}, True, ITERM2),
        ({"LC_TERMINAL": "iTerm2"}, True, ITERM2),
        # WezTerm drew blank rows for the iTerm2 protocol: text unless asked.
        ({"TERM_PROGRAM": "WezTerm"}, True, None),
        (
            {"TERM_PROGRAM": "WezTerm", "OPENADAPT_INLINE_IMAGES": "iterm2"},
            True,
            ITERM2,
        ),
        ({"KITTY_WINDOW_ID": "3"}, True, KITTY),
        ({"TERM": "xterm-kitty"}, True, KITTY),
        ({"TERM_PROGRAM": "ghostty"}, True, KITTY),
        ({"TERM": "xterm-ghostty"}, True, KITTY),
        ({"TERM_PROGRAM": "Apple_Terminal"}, True, None),
        ({"TERM_PROGRAM": "vscode"}, True, None),
        ({}, True, None),
        ({"TERM_PROGRAM": "iTerm.app"}, False, None),
        ({"TERM_PROGRAM": "iTerm.app", "TMUX": "/tmp/tmux"}, True, None),
        ({"TERM_PROGRAM": "iTerm.app", "TERM": "screen-256color"}, True, None),
        ({"TERM_PROGRAM": "iTerm.app", "OPENADAPT_INLINE_IMAGES": "0"}, True, None),
        ({"TMUX": "x", "OPENADAPT_INLINE_IMAGES": "kitty"}, True, KITTY),
    ],
)
def test_image_protocol_detection(environ, isatty, expected):
    assert detect_image_protocol(environ, isatty=isatty) == expected


def test_kitty_payload_is_chunked():
    sequence = image_sequence(b"x" * 10_000, KITTY, cols=40, rows=10)
    chunks = sequence.split("\x1b\\")[:-1]
    assert len(chunks) > 1
    assert chunks[0].startswith("\x1b_Ga=T,f=100,q=2,c=40,r=10,m=1;")
    assert chunks[-1].startswith("\x1b_Gm=0;")
    assert all(len(chunk.split(";", 1)[1]) <= 4096 for chunk in chunks)


def test_beside_image_reserves_rows_and_offsets_the_text():
    block = beside_image("IMG", ["one", "two"], indent=3, cols=40, rows=4)
    assert block.startswith("\n" * 4 + "\x1b[4A")
    assert "\x1b7\x1b[3CIMG\x1b8" in block
    assert "\r\x1b[46Cone\n" in block and "\r\x1b[46Ctwo\n" in block
    assert block.count("\n") == 4 + 4


# ---------------------------------------------------------------------------
# The demonstration ticker reads the recorder's own log
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("event", "label"),
    [
        (
            {"kind": "click", "structural": {"name": "Save Encounter"}},
            "Click Save Encounter",
        ),
        ({"kind": "click"}, "Click"),
        ({"kind": "type", "text": "hello"}, 'Type "hello"'),
        ({"kind": "key", "key": "Enter"}, "Press Enter"),
        ({"kind": "scroll"}, None),
    ],
)
def test_demo_step_labels(event, label):
    assert demo_step_label(event) == label


def test_step_ticker_reports_steps_as_the_recorder_writes_them(tmp_path):
    events = tmp_path / "events.jsonl"
    seen: list[DemoStep] = []
    lines = [
        {"kind": "click", "structural": {"name": "Open"}, "t": 0.31},
        {"kind": "type", "text": "note", "t": 1.02},
    ]

    def write():
        for line in lines:
            with events.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line))
                time.sleep(0.02)  # a half-written line must wait
                handle.write("\n")
            time.sleep(0.08)

    with StepTicker(events, seen.append) as ticker:
        writer = threading.Thread(target=write)
        writer.start()
        time.sleep(0.05)
        writer.join()
    assert [(s.label, s.seconds) for s in seen] == [
        ("Click Open", 0.31),
        ('Type "note"', 1.02),
    ]
    assert ticker.steps == seen


# ---------------------------------------------------------------------------
# Printed commands work as printed
# ---------------------------------------------------------------------------


def _seal_available() -> bool:
    try:
        from openadapt_flow.offline_seal import seal_run  # noqa: F401
    except ImportError:
        return False
    return True


def _console_script() -> Optional[str]:
    candidate = Path(sys.executable).parent / (
        "openadapt.exe" if os.name == "nt" else "openadapt"
    )
    return str(candidate) if candidate.exists() else None


def test_uvx_spelling_reaches_every_printed_command(root, monkeypatch):
    monkeypatch.setattr(sys, "prefix", "/Users/x/.cache/uv/archive-v0/abc")
    outcome = Outcome(root=root, seal=SealFacts("k", 5))
    steps = next_steps(cli._hint, cli._shell_quote, True)(outcome)
    py = f"{sys.version_info[0]}.{sys.version_info[1]}"
    for command in (steps.verify, steps.record, steps.agent):
        assert command.startswith(f"uvx --python {py} openadapt@latest "), command


def test_every_printed_command_answers_help_in_a_fresh_environment(tmp_path):
    """Run each next-step command as printed, plus --help, in a new process.

    The agent command is the one the launcher would print with the installed
    agent. The Seal check is printed only when the engine can sign Seals, so
    it is tested only then.
    """
    pytest.importorskip("openadapt_flow", reason="openadapt-flow not installed")
    executable = _console_script()
    if executable is None:
        pytest.skip("the openadapt console script is not installed")
    root = tmp_path / "openadapt-quickstart"
    root.mkdir()
    outcome = Outcome(root=root, seal=SealFacts("k", 1) if _seal_available() else None)
    steps = next_steps(cli._hint, cli._shell_quote, cli._agent_serves_tutorial())(
        outcome
    )
    commands = [steps.record, steps.agent] + ([steps.verify] if steps.verify else [])
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "OPENADAPT_SEAL_HOME": str(tmp_path / "seal"),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
    }
    for command in commands:
        argv = shlex.split(command)
        assert argv[0] == "openadapt", command
        result = subprocess.run(
            [executable, *argv[1:], "--help"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, (command, result.stdout, result.stderr)
        assert "usage" in (result.stdout + result.stderr).lower(), command


def test_seal_verify_checks_each_sealed_run_in_a_folder(tmp_path, monkeypatch):
    if not _seal_available():
        pytest.skip("this openadapt-flow cannot sign offline Seals")
    from openadapt_flow.offline_seal import seal_run

    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(tmp_path / "seal"))
    root = tmp_path / "openadapt-quickstart"
    for index in (1, 2):
        run = root / f"run-{index}"
        run.mkdir(parents=True)
        (run / "report.json").write_text(
            json.dumps({"execution_outcome": "VERIFIED", "n": index}),
            encoding="utf-8",
        )
        seal_run(run, home=tmp_path / "seal", enqueue=False)
    (root / "bundle").mkdir()

    result = CliRunner().invoke(cli.main, ["seal", "verify", str(root)])
    assert result.exit_code == 0, result.output
    assert "run-1  valid" in result.output and "2 of 2 valid" in result.output

    (root / "run-2" / "report.json").write_text("{}", encoding="utf-8")
    result = CliRunner().invoke(cli.main, ["seal", "verify", str(root)])
    assert result.exit_code == 1
    assert "run-2  not valid" in result.output and "1 of 2 valid" in result.output


def test_seal_verify_names_a_folder_with_no_sealed_run(tmp_path):
    result = CliRunner().invoke(cli.main, ["seal", "verify", str(tmp_path)])
    assert result.exit_code == 1
    assert "no sealed run" in result.output


# ---------------------------------------------------------------------------
# The real thing
# ---------------------------------------------------------------------------


@pytest.mark.real_quickstart
@pytest.mark.skipif(
    os.environ.get("OPENADAPT_REAL_QUICKSTART") != "1",
    reason="set OPENADAPT_REAL_QUICKSTART=1 to drive a real browser (~30 s)",
)
def test_real_quickstart(tmp_path, monkeypatch, capfd):
    from openadapt.quickstart.engine import FlowEngine

    monkeypatch.chdir(tmp_path)
    # Flow's default: checkpoints encrypted under a new local key.
    monkeypatch.delenv("OPENADAPT_FLOW_PLAINTEXT_AT_REST", raising=False)
    monkeypatch.setenv("OPENADAPT_FLOW_AT_REST_HOME", str(tmp_path / "at-rest"))
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(tmp_path / "seal"))
    # The device key goes to a file here, never to the OS keychain.
    monkeypatch.setenv("OPENADAPT_FLOW_KEY_STORE", "file")
    # As a user runs it: no trust root, so the run gate asks for no local
    # qualification certificate (conftest's empty trust dir would).
    monkeypatch.delenv("OPENADAPT_TRUST_DIR", raising=False)
    root = tmp_path / "openadapt-quickstart"
    stream = io.StringIO()
    outcome = run_quickstart(
        root,
        visible=False,
        last_act=True,
        verbose=False,
        steps=_steps,
        stream=stream,
        interactive=False,
    )
    output = stream.getvalue()
    # The quickstart runs the program on FlowEngine.inputs (one new note).
    runs = len(FlowEngine.inputs)
    assert outcome.checked == runs, output
    assert outcome.model_calls == 0
    restart = outcome.restart
    assert restart is not None and restart.held, output
    assert restart.killed and restart.copies == [1, 1]
    assert restart.after[0].skipped and restart.after[0].actions == 0
    assert restart.after[0].ledger_outcome == "VERIFIED"
    assert f"{runs} of {runs} {checked_word()}" in output
    from openadapt_flow import sealed_set
    from openadapt_flow.offline_seal import demo_signer_for, seal_home
    from openadapt_flow.receipt_record import verify_run_receipt
    from openadapt_types.receipt import RoleKey

    demo_key = demo_signer_for(seal_home()).registry_entry()
    demo = demo_key["key_id"]
    pinned = [RoleKey(demo, demo_key["public_key"], "demo")]
    notes = []
    for index in range(1, runs + 1):
        run_dir = root / f"run-{index}"
        # Encrypted by default: read in memory, receipts beside it.
        report = json.loads(sealed_set.read_bytes(run_dir / "report.json"))
        assert report["execution_outcome"] == "VERIFIED"
        assert report["params"]["note"] in output
        notes.append(report["params"]["note"].encode("utf-8"))
        assert sealed_set.is_sealed(run_dir)
        # MockMed is synthetic: the demo key signs the receipt, no machine Seal.
        envelope = json.loads(sealed_set.read_bytes(run_dir / "receipt.json"))
        assert [s["keyid"] for s in envelope["signatures"]] == [demo]
        # The signature verifies under the pinned demo key, over this report.
        verdict = verify_run_receipt(run_dir, pinned)
        assert verdict.ok and verdict.demo, (run_dir, verdict)
        assert not (run_dir / "seal.json").exists()
    checkpoints = root / "run-1" / "checkpoints"
    assert list(checkpoints.glob("*.enc"))
    assert not list(checkpoints.glob("*.json"))
    # Only ciphertext screenshots, frames and typed values on disk. The
    # receipt files are plaintext by design; the receipt pages embed the
    # report (logged); the summary page leaves the screenshots out.
    plain_ok = {"seal.html", "receipt.png", "run-summary.png"}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        data = path.read_bytes()
        if path.name not in plain_ok:
            assert not data.startswith(b"\x89PNG"), path
            assert not data.startswith(b"\xff\xd8\xff"), path
        if path.name != "seal.html":
            for note in notes:
                assert note not in data, path
    for folder in ("recording", "bundle", "run-1", "restart/note-1"):
        assert sealed_set.is_sealed(root / folder), folder
        # Every file on disk is in the folder's index: a plaintext file
        # outside it makes the next read of the folder refuse.
        opened = sealed_set.open_set(root / folder)
        indexed = {
            sealed_set._physical(rel, entry["codec"])
            for rel, entry in opened._files.items()
        }
        assert set(sealed_set._disk_files(root / folder)) <= indexed, folder
    assert "Created a local encryption key" in output
    # Neither the key notice nor a plaintext notice reached the terminal.
    err = capfd.readouterr().err
    assert "Created a local encryption key" not in err
    assert "in plaintext at" not in err


def test_the_seal_page_is_run_ones(tmp_path, monkeypatch):
    """Runs finish in any order; the page the finale opens is the first run's."""

    from openadapt import seal_view
    from openadapt.quickstart import engine
    from openadapt.quickstart.engine import FlowEngine, SealFacts

    written = []
    monkeypatch.setattr(seal_view, "bundle_graph", lambda bundle: {"nodes": []})
    monkeypatch.setattr(
        seal_view,
        "write_seal_page",
        lambda run_dir, **kw: (
            written.append((run_dir.name, kw["about"]["kicker"]))
            or run_dir / "seal.html"
        ),
    )
    runs = [_run(tmp_path, index) for index in (3, 2, 1, 5, 4)]
    for run in runs:
        run.run_dir.mkdir(parents=True)
    # The page is one of the runs seal() counted, here all five.
    monkeypatch.setattr(
        engine,
        "seal_runs",
        lambda runs, **_kw: SealFacts(
            "k", len(runs), verified_runs=tuple(run.run_dir for run in runs)
        ),
    )
    monkeypatch.setattr(engine, "demo_key_registry", lambda: {})
    quickstart = FlowEngine(tmp_path, visible=False)
    assert quickstart.seal(runs) is not None
    pages = quickstart.seal_pages(runs)
    assert pages.verified == tmp_path / "run-1" / "seal.html"
    assert written == [("run-1", "Run 1 of 5")]


# ---------------------------------------------------------------------------
# Review fixes: encryption at rest, recorded compile time, the Seal page
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"OPENADAPT_BUNDLE_KEY": "k"},
        {"OPENADAPT_FLOW_AT_REST": "strict"},
        {"OPENADAPT_FLOW_PLAINTEXT_AT_REST": "operator reason"},
    ],
)
def test_the_quickstart_keeps_flows_encryption_at_rest(monkeypatch, environ):
    """Checkpoints are encrypted by Flow's default; the quickstart sets no opt-out."""
    names = (
        "OPENADAPT_BUNDLE_KEY",
        "OPENADAPT_RECORDING_KEY",
        "OPENADAPT_FLOW_AT_REST",
        "OPENADAPT_FLOW_PLAINTEXT_AT_REST",
        "OPENADAPT_FLOW_SCRUB",
    )
    for name in names:
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    before = {name: os.environ.get(name) for name in names}
    with cli._synthetic_scrub_off():
        inside = {name: os.environ.get(name) for name in names}
    assert inside.pop("OPENADAPT_FLOW_SCRUB") == "off"
    before_scrub = before.pop("OPENADAPT_FLOW_SCRUB")
    assert inside == before
    # Restored afterwards: the scrub-off never outlives the quickstart.
    assert os.environ.get("OPENADAPT_FLOW_SCRUB") == before_scrub


def test_a_recorded_demonstration_times_the_compile_alone():
    from openadapt.quickstart.scene import OPENEMR
    from openadapt.quickstart.view import compile_seconds

    outcome = Outcome(root=Path("qs"))
    outcome.act1_seconds = 0.5
    outcome.demo_steps = [DemoStep(label="Click Save", seconds=36.8)]
    assert compile_seconds(outcome, OPENEMR) == 0.5
    outcome.act1_seconds = 2.0
    outcome.demo_steps = [DemoStep(label="Click Save", seconds=1.6)]
    assert compile_seconds(outcome) == pytest.approx(0.4)


def test_a_captured_stream_never_opens_the_seal_page():
    """Under pytest -s stdout can be a terminal; the stream decides, not stdout."""

    import openadapt.quickstart as quickstart

    assert quickstart._shown(io.StringIO(), lambda: True) is False
    assert quickstart._shown(_Terminal(), lambda: True) is True
    assert quickstart._shown(_Terminal(), lambda: False) is False


def test_flow_engine_reports_four_startup_stages(tmp_path, monkeypatch):
    """FlowEngine emits [1/4]..[4/4] startup milestones so cold starts stay transparent."""

    import contextlib
    import types

    from openadapt.quickstart.engine import FlowEngine

    stopped = []
    prewarm_mod = types.ModuleType("openadapt_flow._prewarm")
    prewarm_mod.start = lambda: None  # type: ignore[attr-defined]
    browser_mod = types.ModuleType("openadapt_flow.backends._browser_process")
    browser_mod.shared_browser = (  # type: ignore[attr-defined]
        lambda *, headless: contextlib.nullcontext()
    )
    fault_mod = types.ModuleType("openadapt_flow.mockmed.fault_server")
    fault_mod.serve = lambda: (  # type: ignore[attr-defined]
        "http://127.0.0.1:9999",
        None,
        lambda: stopped.append(True),
    )

    flow_pkg = types.ModuleType("openadapt_flow")
    flow_pkg._prewarm = prewarm_mod  # type: ignore[attr-defined]
    backends_pkg = types.ModuleType("openadapt_flow.backends")
    mockmed_pkg = types.ModuleType("openadapt_flow.mockmed")

    for name, mod in (
        ("openadapt_flow", flow_pkg),
        ("openadapt_flow._prewarm", prewarm_mod),
        ("openadapt_flow.backends", backends_pkg),
        ("openadapt_flow.backends._browser_process", browser_mod),
        ("openadapt_flow.mockmed", mockmed_pkg),
        ("openadapt_flow.mockmed.fault_server", fault_mod),
    ):
        monkeypatch.setitem(sys.modules, name, mod)

    seen: list[tuple[str, bool]] = []
    stream = io.StringIO()
    view = PlainView(stream)

    def record_progress(text: str, milestone: bool) -> None:
        seen.append((text, milestone))
        view.setup_progress(text, milestone)

    engine = FlowEngine(tmp_path / "qs", visible=False)
    engine.set_progress(record_progress)
    engine._start_runtime()
    try:
        assert engine._base_url == "http://127.0.0.1:9999"
    finally:
        engine.__exit__(None, None, None)

    assert [m for _, m in seen] == [True, True, True, True]
    assert [t.split(" ", 1)[0] for t, _ in seen] == ["[1/4]", "[2/4]", "[3/4]", "[4/4]"]
    rendered = stream.getvalue()
    assert "[1/4] Loading OpenAdapt runtime" in rendered
    assert "[4/4] Starting synthetic clinic app" in rendered
    assert stopped == [True]


def test_next_steps_bridge_uses_record_and_checked_write(root):
    uvx_steps = next_steps(
        lambda rest: f"uvx --python 3.12 openadapt@latest {rest}",
        cli._shell_quote,
        True,
    )(Outcome(root=root))
    assert (
        uvx_steps.record
        == "uvx --python 3.12 openadapt@latest record --backend web --url "
        "https://your-app.example --out my-task"
    )
    assert 'checked_write("verify.yaml", values)' in uvx_steps.verify_snippet


def test_quickstart_yes_flag_disables_interactive_and_publish_offer(
    tmp_path, monkeypatch
):
    """``openadapt quickstart --yes`` runs straight through without prompts."""
    from click.testing import CliRunner

    captured: dict[str, object] = {}

    def fake_run_quickstart(root, **kwargs):
        captured["interactive"] = kwargs.get("interactive")
        captured["steps"] = kwargs["steps"](Outcome(root=root))
        return Outcome(root=root)

    monkeypatch.setattr(cli, "_flow_runs_quickstart", lambda: True)
    monkeypatch.setattr(cli, "_quickstart_publish_offer", lambda: lambda *a, **k: False)
    monkeypatch.setattr("openadapt.quickstart.run_quickstart", fake_run_quickstart)

    result = CliRunner().invoke(
        cli.main, ["quickstart", "--yes", "--out", str(tmp_path / "qs")]
    )
    assert result.exit_code == 0, result.output
    assert captured["interactive"] is False
    assert captured["steps"].offer_publish is None


def test_quickstart_defaults_non_interactive_under_ci_even_with_tty(
    tmp_path, monkeypatch
):
    """A PTY in CI must not block on ``Press Enter``."""
    import openadapt.quickstart as quickstart_mod
    from openadapt.quickstart.scene import MOCKMED

    seen: dict[str, object] = {}

    class FakeEngine:
        root = tmp_path / "qs"
        visible = False
        scene = MOCKMED

        def __init__(self, root, *, visible, pace_s=0.0):
            self.root = root
            self.visible = visible

    def fake_run_story(engine, view, **kwargs):
        seen["interactive"] = kwargs["interactive"]
        return Outcome(root=engine.root)

    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(sys, "stdin", _Terminal())
    monkeypatch.setattr("openadapt.quickstart.engine.FlowEngine", FakeEngine)
    monkeypatch.setattr(quickstart_mod, "run_story", fake_run_story)

    quickstart_mod.run_quickstart(
        tmp_path / "qs",
        visible=False,
        last_act=True,
        verbose=False,
        steps=lambda o: NextSteps(verify=None, record="r", agent="a"),
        stream=_Terminal(),
    )
    assert seen["interactive"] is False


# ---------------------------------------------------------------------------
# The save that only looks fine
# ---------------------------------------------------------------------------


def test_the_save_that_only_looks_fine_is_stopped_at_the_reopened_record(root):
    output, outcome = _plain(FakeEngine(root))
    act = output[output.index("[5/6] ") : output.index("[6/6] ")]
    assert act.startswith("[5/6] Run it against a faulty server\n")
    assert "saved record is missing the typed note" in act
    assert '"Recheck blood pressure next month"' in act
    assert 'form closed · no error shown · "saved" message · note shown' in act
    assert "✗ Note: typed value not found" in act
    assert "■ STOPPED: a person needs to check the record" in act
    assert "A person checks the record before anything is retried." not in act
    assert "Only the reopened record" not in act
    assert outcome.catch is not None and outcome.catch.caught
    assert "Total: 8 saves · ✓ 7 VERIFIED · ■ 1 STOPPED" in output


def test_a_screen_flag_the_run_did_not_observe_is_not_claimed(root):
    check = _check(
        checked_how="unchecked",
        fields_read=0,
        fields_matched=0,
        error_shown=None,
    )
    output, outcome = _plain(
        FakeEngine(root, catch={"check": check, "screen_showed_note": False})
    )
    act = output[output.index("[5/6] ") : output.index("[6/6] ")]
    assert "· errors not observed" in act
    assert "no error shown" not in act
    assert "note shown" not in act
    # Without the error flag the save's screen wasn't seen to look right, so
    # the stop isn't attributed to the reopened record.
    assert outcome.catch is not None and not outcome.catch.caught
    assert "Only the reopened record" not in act
    assert "Next: The save that only looked fine wasn't caught" in output


def test_a_save_that_only_looks_fine_but_verified_fails_the_quickstart(root):
    output, outcome = _plain(
        FakeEngine(
            root,
            catch={
                "execution_outcome": "VERIFIED",
                "transaction_outcome": "VERIFIED",
                "check": _check(),
                "escalated": False,
            },
        )
    )
    assert "VERIFIED (expected a stop; treat this build as broken)" in output
    assert "Next: The save that only looked fine wasn't caught" in output
    assert "claude mcp add" not in output


def test_openemr_has_no_looks_fine_act(root):
    engine = FakeEngine(root, act3="break")
    output, outcome = _plain(engine)
    assert "looks fine" not in engine.calls
    assert outcome.catch is None
    assert "[5/5] " in output


def test_flagged_for_review_only_when_the_run_left_it_to_a_person(root):
    from openadapt.quickstart.view import catch_verdict

    assert catch_verdict(_catch(root)) == "STOPPED: a person needs to check the record"
    unflagged = _catch(root, transaction_outcome="HALTED", escalated=False)
    assert unflagged.caught
    assert catch_verdict(unflagged) == "STOPPED, not marked done"


def test_the_total_counts_only_saves_and_names_every_verdict(root):
    from openadapt.quickstart.view import tally_line

    marks = Marks("utf-8")
    outcome = Outcome(root=root)
    outcome.runs = [
        _run(root, 1),
        _run(root, 2, checked=False, execution_outcome="HALTED"),
        _run(root, 3, checked=False, execution_outcome="FAILED"),
        # Stopped before its first click: it never reached a save.
        _run(root, 4, checked=False, execution_outcome="HALTED", not_ready=True),
    ]
    outcome.catch = _catch(root)
    line = tally_line(outcome, marks)
    assert line is not None
    assert line.startswith("4 saves · ✓ 1 VERIFIED · ■ 2 STOPPED · ✗ 1 not VERIFIED")
