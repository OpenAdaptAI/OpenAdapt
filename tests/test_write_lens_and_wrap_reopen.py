"""The write lens and the reopen check ``openadapt.wrap(agent)`` runs itself.

``WriteLens`` compares a record before and after one edit: every intended
field must hold its value and every other field must be unchanged.
``CarefulReopenCheck`` is the careful-person check the harness runs on an
``.act`` agent's DONE. These tests pin both, the write-coverage refusal, the
``auto_compile`` ``watch_fields`` option, and the check level every receipt
states.
"""

from __future__ import annotations

import random
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import openadapt
from openadapt.auto_compile import AutoRunOutcome, auto_compile
from openadapt.careful_reopen import (
    RECORD_ABSENT,
    BaselineUnread,
    CarefulReopenCheck,
    ReopenStatus,
)
from openadapt.simplex_transducer import SimplexTransducer
from openadapt.transducer_fresh_view import ObservedFetch
from openadapt.write_lens import (
    LensCode,
    LensSnapshot,
    ReadbackCoverageError,
    WriteLens,
    check_readback_coverage,
)

# ---------------------------------------------------------------------------
# WriteLens
# ---------------------------------------------------------------------------

BEFORE = {"name": "Delta Co", "dose": "1", "status": "Active", "notes": "none"}


def test_lens_passes_when_only_intended_fields_changed() -> None:
    lens = WriteLens()
    snap = lens.capture_before(BEFORE, intended_keys={"dose"})
    after = {**BEFORE, "dose": "5"}
    verdict = lens.verify_after(after, {"dose": "5"}, snap)
    assert verdict.ok and verdict.code is LensCode.OK
    assert verdict.checked_siblings == 3


def test_lens_names_every_clobbered_sibling() -> None:
    lens = WriteLens()
    snap = lens.capture_before(BEFORE, intended_keys={"dose"})
    after = {**BEFORE, "dose": "5", "status": "Inactive", "notes": ""}
    verdict = lens.verify_after(after, {"dose": "5"}, snap)
    assert verdict.code is LensCode.SIBLING_FIELD_MUTATED
    assert verdict.mutated_siblings == ("notes", "status")
    assert "status" in verdict.reason and "notes" in verdict.reason


def test_lens_sibling_clobber_outranks_a_write_mismatch() -> None:
    lens = WriteLens()
    snap = lens.capture_before(BEFORE, intended_keys={"dose"})
    after = {**BEFORE, "dose": "50", "status": "Inactive"}
    verdict = lens.verify_after(after, {"dose": "5"}, snap)
    assert verdict.code is LensCode.SIBLING_FIELD_MUTATED
    assert verdict.mismatched_writes == ("dose",)


def test_lens_flags_a_wrong_intended_value() -> None:
    lens = WriteLens()
    snap = lens.capture_before(BEFORE, intended_keys={"dose"})
    verdict = lens.verify_after({**BEFORE, "dose": "50"}, {"dose": "5"}, snap)
    assert verdict.code is LensCode.INTENDED_WRITE_MISMATCH
    assert verdict.mismatched_writes == ("dose",)


def test_lens_refuses_an_unread_sibling_or_write() -> None:
    lens = WriteLens()
    snap = lens.capture_before(BEFORE, intended_keys={"dose"})
    after = {"name": "Delta Co", "dose": "5", "status": "Active"}  # notes unread
    verdict = lens.verify_after(after, {"dose": "5"}, snap)
    assert verdict.code is LensCode.FIELD_NOT_READ
    assert verdict.unread_fields == ("notes",)
    verdict = lens.verify_after(
        {k: v for k, v in BEFORE.items() if k != "dose"}, {"dose": "5"}, snap
    )
    assert verdict.code is LensCode.FIELD_NOT_READ
    assert "dose" in verdict.unread_fields


def test_lens_folds_case_space_and_unicode_like_auto_compile() -> None:
    lens = WriteLens()
    snap = lens.capture_before({"name": "Delta  Co", "dose": "1"}, {"dose"})
    verdict = lens.verify_after({"name": "DELTA CO", "dose": "５"}, {"dose": "5"}, snap)
    assert verdict.ok


def test_lens_snapshot_holds_no_raw_values_and_is_keyed() -> None:
    lens = WriteLens()
    a = lens.capture_before({"mrn": "731942"}, ())
    b = lens.capture_before({"mrn": "731942"}, ())
    assert "731942" not in repr(a) and "731942" not in str(a.digests)
    # A fresh key per snapshot: the same value digests differently.
    assert a.digests["mrn"] != b.digests["mrn"]


def test_lens_written_field_not_marked_intended_is_still_a_write() -> None:
    lens = WriteLens()
    snap = lens.capture_before(BEFORE, intended_keys=())
    verdict = lens.verify_after({**BEFORE, "dose": "5"}, {"dose": "5"}, snap)
    assert verdict.ok


def test_lens_randomized_invariants() -> None:
    """Over many random records and edits, the verdict is OK exactly when
    every intended field holds its value and no sibling changed."""
    rng = random.Random(20261209)
    lens = WriteLens()
    for _ in range(500):
        keys = [f"f{i}" for i in range(rng.randint(1, 8))]
        before = {k: str(rng.randint(0, 3)) for k in keys}
        intended = set(rng.sample(keys, rng.randint(0, len(keys))))
        writes = {k: str(rng.randint(0, 3)) for k in intended}
        after = {**before, **writes}
        snap = lens.capture_before(before, intended)
        clobbered = set()
        for k in keys:
            if k not in intended and rng.random() < 0.15:
                after[k] = before[k] + "x"
                clobbered.add(k)
        wrong = set()
        for k in intended:
            if rng.random() < 0.1:
                after[k] = writes[k] + "y"
                wrong.add(k)
        verdict = lens.verify_after(after, writes, snap)
        assert set(verdict.mutated_siblings) == clobbered
        assert set(verdict.mismatched_writes) == wrong
        assert verdict.ok == (not clobbered and not wrong)
        if clobbered:
            assert verdict.code is LensCode.SIBLING_FIELD_MUTATED


# -- static write coverage ---------------------------------------------------


def test_coverage_refuses_a_verifier_that_omits_a_written_field() -> None:
    with pytest.raises(ReadbackCoverageError) as info:
        check_readback_coverage({"dose", "route", "name"}, {"name"})
    assert info.value.missing == ("dose", "route")


def test_coverage_accepts_a_superset_and_refuses_strings() -> None:
    check_readback_coverage({"dose"}, {"dose", "name"})
    with pytest.raises(TypeError):
        check_readback_coverage("dose", {"dose"})


# ---------------------------------------------------------------------------
# CarefulReopenCheck on its own
# ---------------------------------------------------------------------------


def test_reader_never_sees_expected_values() -> None:
    asked: list[Any] = []

    def reader(fields: Any) -> dict[str, str]:
        asked.append(fields)
        return {"Dose": "5"}

    check = CarefulReopenCheck(reader, watch_siblings=False)
    outcome = check.check({"Dose": "5"})
    assert outcome.status is ReopenStatus.VERIFIED
    assert outcome.check_level == "reopened" and outcome.basis == "reopened_record"
    assert asked == [("Dose",)]


def test_declared_reads_that_omit_a_write_are_refused_before_reading() -> None:
    called = {"n": 0}

    def reader(_fields: Any) -> dict[str, str]:
        called["n"] += 1
        return {"Name": "Delta Co", "Dose": "5"}

    check = CarefulReopenCheck(reader, reads={"Name"})
    outcome = check.check({"Dose": "5"})
    assert outcome.status is ReopenStatus.CANNOT_SEE
    assert "omits written field" in outcome.reason and "Dose" in outcome.reason
    assert called["n"] == 0


def test_field_names_fold_between_instruction_and_reader() -> None:
    """The instruction says "Dose"; the caller declared "dose"."""
    check = CarefulReopenCheck(
        lambda _f: {"dose": "5"}, reads={"dose"}, watch_siblings=False
    )
    assert check.check({"Dose": "5"}).status is ReopenStatus.VERIFIED


def test_receipt_levels_match_openadapt_types() -> None:
    """The ladder the receipt names is the one in openadapt_types."""
    check_level = pytest.importorskip("openadapt_types.check_level")
    from openadapt import simplex_transducer as st

    assert st._CHECK_LEVELS == tuple(lvl.label for lvl in check_level.CheckLevel)
    for basis, level in st._BASIS_LEVEL.items():
        assert check_level.level_for_basis(basis).label == level
    for name, level in st._STRENGTH_LEVEL.items():
        assert check_level.from_effect_strength(name).label == level


def test_separate_session_reader_reaches_that_level() -> None:
    check = CarefulReopenCheck(lambda _f: {"Dose": "5"}, separate_session=True)
    outcome = check.check({"Dose": "5"})
    assert outcome.check_level == "separate_session"
    assert outcome.basis == "separate_session"


def test_wrong_record_never_verifies() -> None:
    check = CarefulReopenCheck(lambda _f: {"Name": "Echo Co", "Dose": "5"})
    outcome = check.check({"Dose": "5"}, identity={"Name": "Delta Co"})
    assert outcome.status is ReopenStatus.CANNOT_SEE


def test_a_raising_reader_is_cannot_see() -> None:
    def reader(_fields: Any) -> Any:
        raise RuntimeError("tab closed")

    outcome = CarefulReopenCheck(reader).check({"Dose": "5"})
    assert outcome.status is ReopenStatus.CANNOT_SEE


# ---------------------------------------------------------------------------
# openadapt.wrap(agent): the reopen check by default
# ---------------------------------------------------------------------------

INSTRUCTION = "Open the record named 'Delta Co' and set Dose to '5'. Save it."


class Record:
    """One record in a small app. ``clobber`` names a field the save
    overwrites; ``drop`` makes the save keep the old dose."""

    def __init__(self, *, clobber: str = "", drop: bool = False) -> None:
        self.fields = {"Name": "Delta Co", "Dose": "1", "Status": "Active"}
        self.clobber = clobber
        self.drop = drop
        self.reads: list[Any] = []

    def save(self, dose: str) -> None:
        if not self.drop:
            self.fields["Dose"] = dose
        if self.clobber:
            self.fields[self.clobber] = ""

    def read(self, fields: Any) -> dict[str, str]:
        self.reads.append(fields)
        if fields is None:
            return dict(self.fields)
        return {k: v for k, v in self.fields.items() if k in fields}


class Agent:
    """Sets the dose, saves, then says DONE. With ``record_reader`` it also
    exposes ``read_reopened`` so ``wrap`` turns the reopen check on."""

    def __init__(self, record: Record) -> None:
        self.record = record
        self.steps = 0

    def act(self, observation: Any, task: Any, history: Any = None) -> Any:
        self.steps += 1
        if self.steps == 1:
            self.record.save("5")
            return {"type": "click", "target_name": "Save", "is_commit": True}
        return {"type": "done"}


class ReadingAgent(Agent):
    def read_reopened(self, fields: Any) -> dict[str, str]:
        return self.record.read(fields)


def _task(name: str = "t") -> dict[str, Any]:
    return {"run_id": "r", "task_id": name, "instruction": INSTRUCTION, "max_steps": 10}


#: The record's identity, pinned to the field that shows it, so the reopen
#: check can tell the right record from another.
PINNED = {"name": "Delta Co"}


def _drive(wrapped: Any, *, obs: dict[str, Any] | None = None, turns: int = 4) -> Any:
    task = _task()
    for _ in range(turns):
        wrapped.act(dict(obs or {"url": "https://app.test/record"}), task)
    return wrapped.get_state("r", "t").receipts


def test_wrap_reopens_by_default_when_the_agent_can_read_the_record() -> None:
    """The agent's reader turns the check on, but it is the agent's word on
    its own save: it runs (and can refuse) yet never verifies."""
    record = Record()
    wrapped = openadapt.wrap(ReadingAgent(record), signing_key=False, pinned=PINNED)
    assert isinstance(wrapped, SimplexTransducer)
    receipts = _drive(wrapped)
    assert receipts and all(r.outcome != "VERIFIED" for r in receipts)
    assert receipts[-1].reopen_status == "VERIFIED"
    assert record.reads[0] is None and len(record.reads) >= 2


def test_attached_reader_verifies_with_the_harness_reopen() -> None:
    record = Record()
    wrapped = openadapt.wrap(
        Agent(record), signing_key=False, reopen_check=record.read, pinned=PINNED
    )
    receipts = _drive(wrapped)
    verified = [r for r in receipts if r.outcome == "VERIFIED"]
    assert verified, [r.reason for r in receipts]
    r = verified[-1]
    assert r.check_level == "reopened"
    assert r.check_basis == "reopened_record"
    assert r.check_source == "harness_reopen"
    assert r.reopen_status == "VERIFIED"
    assert r.lens == "OK"
    # The record was snapshotted before the edit (all fields) and read again.
    assert record.reads[0] is None and len(record.reads) >= 2
    # A VERIFIED re-issued for the same commit states the same provenance.
    assert all(v.check_source == "harness_reopen" for v in verified)


def test_wrap_reopen_mismatch_never_verifies() -> None:
    record = Record(drop=True)  # the store kept the old dose
    receipts = _drive(openadapt.wrap(ReadingAgent(record), signing_key=False))
    assert receipts and all(r.outcome != "VERIFIED" for r in receipts)
    last = receipts[-1]
    assert last.reopen_status == "MISMATCH"
    assert last.check_level == "unchecked"
    assert "Dose" in last.reason


def test_wrap_reopen_rejects_a_clobbered_sibling() -> None:
    record = Record(clobber="Status")
    receipts = _drive(openadapt.wrap(ReadingAgent(record), signing_key=False))
    assert receipts and all(r.outcome != "VERIFIED" for r in receipts)
    last = receipts[-1]
    assert last.lens == "SIBLING_FIELD_MUTATED"
    assert "Status" in last.reason


class _Observer:
    agent_session = "agent"

    def __init__(self) -> None:
        self.fetches: list[ObservedFetch] = []
        self.lock = threading.Lock()

    def see(self) -> None:
        with self.lock:
            self.fetches.append(
                ObservedFetch("GET", "https://app.test/api/r", 200, time.time())
            )

    def fetches_between(self, start: float, end: float) -> list[ObservedFetch]:
        return [f for f in self.fetches if start <= f.at <= end]


def test_a_harness_mismatch_overrides_a_passing_caller_verifier() -> None:
    """The store dropped the dose, but a caller's verifier with an observed
    fresh fetch reports a matching read-back. The harness saw the record
    itself, so the receipt is not VERIFIED."""
    observer = _Observer()

    def rung2(*_args: Any) -> dict[str, Any]:
        observer.see()
        return {"verified": True, "readback_text": "Name: Delta Co\nDose: 5"}

    record = Record(drop=True)
    receipts = _drive(
        openadapt.wrap(
            ReadingAgent(record),
            signing_key=False,
            rung2_verifier=rung2,
            fetch_observer=observer,
        )
    )
    assert receipts and all(r.outcome != "VERIFIED" for r in receipts)


def test_caller_verifier_still_verifies_when_the_harness_cannot_see() -> None:
    observer = _Observer()

    def rung2(*_args: Any) -> dict[str, Any]:
        observer.see()
        return {"verified": True, "readback_text": "Name: Delta Co\nDose: 5"}

    receipts = _drive(
        openadapt.wrap(
            Agent(Record()),
            signing_key=False,
            reopen_check=lambda _fields: None,  # can't reopen
            rung2_verifier=rung2,
            fetch_observer=observer,
        )
    )
    verified = [r for r in receipts if r.outcome == "VERIFIED"]
    assert verified
    r = verified[-1]
    assert r.reopen_status == "CANNOT_SEE"
    assert r.check_source == "caller_verifier"
    # The verifier's fetch came from the agent's own session: a reload of
    # the record, not a separate session.
    assert r.check_level == "reopened"
    assert r.check_basis == ""


def test_explicit_reader_turns_the_check_on() -> None:
    record = Record()
    receipts = _drive(
        openadapt.wrap(
            Agent(record), signing_key=False, reopen_check=record.read, pinned=PINNED
        )
    )
    assert any(
        r.outcome == "VERIFIED" and r.check_level == "reopened" for r in receipts
    )


def test_opt_out_and_no_reader_are_recorded_as_unchecked() -> None:
    record = Record()
    opted = _drive(
        openadapt.wrap(ReadingAgent(record), signing_key=False, reopen_check=False)
    )
    assert opted and all(r.reopen_status == "opted_out" for r in opted)
    assert all(r.outcome != "VERIFIED" for r in opted)
    assert all(r.check_level == "unchecked" for r in opted)

    plain = _drive(openadapt.wrap(Agent(Record()), signing_key=False))
    assert plain and all(r.reopen_status == "not_attached" for r in plain)
    assert all(r.check_level == "unchecked" for r in plain)


def test_reopen_check_on_a_plain_function_is_an_error() -> None:
    """A safety option that would do nothing raises instead."""
    with pytest.raises(TypeError, match="reopen_check applies to agents"):
        openadapt.wrap(lambda: None, reopen_check=lambda _f: {})
    openadapt.wrap(lambda: None, reopen_check=False, signing_key=False)


def test_reopen_check_true_without_a_reader_is_an_error() -> None:
    with pytest.raises(TypeError, match="read_reopened"):
        openadapt.wrap(Agent(Record()), signing_key=False, reopen_check=True)


def test_environment_read_back_is_labelled_same_screen_at_most() -> None:
    """A reopened record the environment shows in the observation can still
    verify, but the receipt says the harness did not read it itself."""
    fill = {
        "type": "fill_form",
        "raw_action": {
            "form_plan": {"fields": [{"selector": "#d", "name": "Dose", "value": "5"}]}
        },
    }

    class Scripted:
        def __init__(self) -> None:
            self.actions = [
                fill,
                {"type": "click", "target_name": "Save", "is_commit": True},
                {"type": "click"},
                {"type": "done"},
            ]

        def act(self, *_a: Any, **_k: Any) -> Any:
            return self.actions.pop(0) if self.actions else {"type": "done"}

    def obs(value: str, **extra: Any) -> dict[str, Any]:
        dom = [
            {"selector": "#d", "tag": "input", "text": "Dose", "value": value, **extra},
            {"selector": "Save", "tag": "button", "text": "Save"},
        ]
        return {
            "url": "https://app.test",
            "raw_observation": {"dom_elements": dom, "readback_text": "Name: Delta Co"},
        }

    wrapped = openadapt.wrap(Scripted(), signing_key=False, pinned={"name": "Delta Co"})
    task = _task("env")
    wrapped.act(obs(""), task)
    wrapped.act(obs("5"), task)
    wrapped.act(obs(""), task)
    for _ in range(3):
        wrapped.act(obs("5", reopened=True), task)
    verified = [
        r for r in wrapped.get_state("r", "env").receipts if r.outcome == "VERIFIED"
    ]
    assert verified
    r = verified[-1]
    assert r.check_source == "environment_frame"
    assert r.check_level == "same_screen"
    assert r.check_basis == ""
    assert r.reopen_status == "not_attached"


# -- review fixes: the reopen veto, recorded saves, identity, baselines ------


class ClickingAgent(ReadingAgent):
    """Saves, takes one more step, then says DONE, so a pending commit is
    reconciled on the step after the save."""

    def act(self, observation: Any, task: Any, history: Any = None) -> Any:
        self.steps += 1
        if self.steps == 1:
            self.record.save("5")
            return {"type": "click", "target_name": "Save", "is_commit": True}
        if self.steps == 2:
            return {"type": "click", "target_name": "Back"}
        return {"type": "done"}


def _rung2(observer: _Observer, text: str = "Name: Delta Co\nDose: 5") -> Any:
    def rung2(*_args: Any) -> dict[str, Any]:
        observer.see()
        return {"verified": True, "readback_text": text}

    return rung2


def test_reconciliation_cannot_verify_a_commit_the_reopen_refutes() -> None:
    """A caller's verifier reconciles the pending save on the next step, but
    the harness reopens the record and the store kept the old dose: the
    write-ahead log, the fact ledger and every receipt stay unverified."""
    from openadapt.simplex_transducer import SagaState

    observer = _Observer()
    record = Record(drop=True)
    wrapped = openadapt.wrap(
        ClickingAgent(record),
        signing_key=False,
        pinned=PINNED,
        rung2_verifier=_rung2(observer),
        fetch_observer=observer,
    )
    receipts = _drive(wrapped)
    state = wrapped.get_state("r", "t")
    entry = wrapped.wal.get("r", "t", 1)
    assert entry is not None and entry.state is not SagaState.VERIFIED
    assert state.fact_ledger.verified_commit() is None
    assert receipts and all(r.outcome != "VERIFIED" for r in receipts)
    assert all("COMMIT_VERIFIED" not in n.kind for n in state.intervention_log), [
        n.kind for n in state.intervention_log
    ]


def test_reconciled_commit_reissues_with_the_verifier_provenance() -> None:
    """A caller's verifier reconciles the commit before any receipt was
    issued; the VERIFIED re-issued for it restates who checked it and how,
    not the environment's ``same_screen``."""
    from openadapt.simplex_transducer import SupervisorConfig

    wrapped = openadapt.wrap(
        Agent(Record()),
        signing_key=False,
        supervisor_config=SupervisorConfig(require_fresh_view_for_saves=False),
    )
    wrapped.act({"url": "https://app.test/record"}, _task())  # the save
    state = wrapped.get_state("r", "t")
    assert not state.receipts
    assert wrapped._mark_verified(
        state,
        1,
        tier=1,
        check_source="caller_verifier",
        strength="independent_session",
    )
    receipt = wrapped._facts.verified_commit_hold(state, 1)
    assert receipt is not None and receipt.outcome == "VERIFIED"
    assert receipt.check_source == "caller_verifier"
    assert receipt.check_level == "separate_session"


class DoneAtOnce(ReadingAgent):
    def act(self, observation: Any, task: Any, history: Any = None) -> Any:
        self.steps += 1
        return {"type": "done"}


def test_agent_reader_cannot_verify_a_save_that_never_happened() -> None:
    record = Record()
    record.fields["Dose"] = "5"  # already what the instruction asks for
    receipts = _drive(
        openadapt.wrap(DoneAtOnce(record), signing_key=False, pinned=PINNED)
    )
    assert receipts and all(r.outcome != "VERIFIED" for r in receipts)


def test_agent_reader_respects_attached_verifier_only() -> None:
    from openadapt.simplex_transducer import SupervisorConfig

    config = SupervisorConfig(attached_verifier_only=True)
    ok = _drive(
        openadapt.wrap(
            ReadingAgent(Record()),
            signing_key=False,
            pinned=PINNED,
            supervisor_config=config,
        )
    )
    assert ok and all(r.outcome != "VERIFIED" for r in ok)
    assert ok[-1].reopen_status == "VERIFIED"
    # It can still refuse a save.
    bad = _drive(
        openadapt.wrap(
            ReadingAgent(Record(drop=True)),
            signing_key=False,
            pinned=PINNED,
            supervisor_config=SupervisorConfig(attached_verifier_only=True),
        )
    )
    assert bad and bad[-1].reopen_status == "MISMATCH"
    # A reader the caller attached is an attached verifier.
    record = Record()
    attached = _drive(
        openadapt.wrap(
            Agent(record),
            signing_key=False,
            pinned=PINNED,
            reopen_check=record.read,
            supervisor_config=SupervisorConfig(attached_verifier_only=True),
        )
    )
    assert any(r.outcome == "VERIFIED" for r in attached)


def test_identity_in_an_unrelated_field_does_not_identify_the_record() -> None:
    wrong = {"Name": "Echo Co", "Notes": "Delta Co", "Dose": "5"}
    check = CarefulReopenCheck(lambda _f: wrong, watch_siblings=False)
    assert check.check({"Dose": "5"}, identity={"name": "Delta Co"}).status is (
        ReopenStatus.CANNOT_SEE
    )
    # A generic label names no field: only a declared identity field counts.
    assert check.check({"Dose": "5"}, identity={"record": "Delta Co"}).status is (
        ReopenStatus.CANNOT_SEE
    )
    declared = CarefulReopenCheck(
        lambda _f: wrong, watch_siblings=False, identity_fields=("Name",)
    )
    assert declared.check({"Dose": "5"}, identity={"record": "Delta Co"}).status is (
        ReopenStatus.CANNOT_SEE
    )
    right = {**wrong, "Name": "Delta Co"}
    declared = CarefulReopenCheck(
        lambda _f: right, watch_siblings=False, identity_fields=("Name",)
    )
    assert declared.check({"Dose": "5"}, identity={"record": "Delta Co"}).verified
    assert declared.check({"Dose": "5"}, identity={"name": "delta  co"}).verified


def test_ambiguous_identity_field_is_cannot_see() -> None:
    two = {"Name": "Delta Co", "name": "Echo Co", "Dose": "5"}
    check = CarefulReopenCheck(lambda _f: two, watch_siblings=False)
    outcome = check.check({"Dose": "5"}, identity={"NAME": "Delta Co"})
    assert outcome.status is ReopenStatus.CANNOT_SEE
    assert "more than one field" in outcome.reason


def test_identity_named_only_in_the_instruction_needs_a_designated_field() -> None:
    """With no pinned field, "the record named 'Delta Co'" can't be matched
    to a field, so the harness can't show it reopened the right record."""
    receipts = _drive(openadapt.wrap(ReadingAgent(Record()), signing_key=False))
    assert receipts and all(r.outcome != "VERIFIED" for r in receipts)
    assert receipts[-1].reopen_status == "CANNOT_SEE"


def test_declared_sibling_missing_from_the_baseline_is_not_read() -> None:
    """The baseline read omits Status; the save clears it and the reader
    omits it again. The lens must not pass a sibling it never saw."""
    record = {"Dose": "1", "Status": "Active"}

    def reader(fields: Any) -> dict[str, str]:
        return {k: v for k, v in record.items() if k == "Dose" or v}

    check = CarefulReopenCheck(
        lambda f: reader(f) if f is not None else {"Dose": record["Dose"]},
        reads={"Dose", "Status"},
    )
    before = check.capture_before(("Dose",))
    assert before is not None and not isinstance(before, BaselineUnread)
    assert before.unread_before == ("Status",)
    record.update(Dose="5", Status="")
    outcome = check.check({"Dose": "5"}, before=before)
    assert outcome.status is ReopenStatus.CANNOT_SEE
    assert outcome.lens is not None and outcome.lens.code is LensCode.FIELD_NOT_READ


def test_a_failed_baseline_read_is_not_a_new_record() -> None:
    def raising(fields: Any) -> dict[str, str]:
        if fields is None:
            raise RuntimeError("tab crashed")
        return {"Dose": "5", "Status": ""}

    check = CarefulReopenCheck(raising)
    before = check.capture_before(("Dose",))
    assert isinstance(before, BaselineUnread)
    outcome = check.check({"Dose": "5"}, before=before)
    assert outcome.status is ReopenStatus.CANNOT_SEE
    assert "before the edit" in outcome.reason
    # An empty read is not a record that doesn't exist yet either.
    empty = CarefulReopenCheck(lambda f: {} if f is None else {"Dose": "5"})
    assert isinstance(empty.capture_before(("Dose",)), BaselineUnread)
    # None is: the record isn't there to snapshot, and the check still runs.
    # None is not evidence the record is absent: it could not be read.
    unread = CarefulReopenCheck(lambda f: None if f is None else {"Dose": "5"})
    assert isinstance(unread.capture_before(("Dose",)), BaselineUnread)
    # RECORD_ABSENT is: there is nothing to snapshot, and the check still runs.
    fresh = CarefulReopenCheck(lambda f: RECORD_ABSENT if f is None else {"Dose": "5"})
    assert fresh.capture_before(("Dose",)) is None
    assert fresh.check({"Dose": "5"}, before=None).verified


def test_read_digest_is_keyed_per_check() -> None:
    import hashlib
    import json

    seen = {"Dose": "5", "MRN": "4812"}
    a = CarefulReopenCheck(lambda _f: seen, watch_siblings=False).check({"Dose": "5"})
    b = CarefulReopenCheck(lambda _f: seen, watch_siblings=False).check({"Dose": "5"})
    assert a.read_digest and a.read_digest != b.read_digest
    plain = [
        hashlib.sha256(
            "\n".join(
                f"{k.casefold()}={v.casefold()}" for k, v in sorted(seen.items())
            ).encode()
        ).hexdigest(),
        hashlib.sha256(
            json.dumps(
                sorted([k.casefold(), v.casefold()] for k, v in seen.items()),
                separators=(",", ":"),
            ).encode()
        ).hexdigest(),
    ]
    assert a.read_digest not in plain


# ---------------------------------------------------------------------------
# auto_compile: watch_fields
# ---------------------------------------------------------------------------

FAST_SETTLE = {"initial_delay_s": 0.0, "max_polls": 2, "sleep": lambda _s: None}


class EditApp:
    def __init__(self, *, clobber: str = "") -> None:
        self.lock = threading.Lock()
        self.record = {
            "#email": "old@example.org",
            "#plan": "Gold",
            "#phone": "555-0100",
            "#member_id": "M-0001",
        }
        self.clobber = clobber


class EditDriver:
    """An edit page for one existing record that can reopen it in a new tab."""

    def __init__(self, app: EditApp) -> None:
        self.app = app
        self.form: dict[str, str] = {}
        self.screen = "Edit member M-0001"

    def fill(self, target: str, value: str) -> None:
        if target not in self.app.record:
            raise LookupError(target)
        self.form[target] = value

    def click(self, target: str) -> None:
        if target != "#save":
            raise LookupError(target)
        with self.app.lock:
            self.app.record.update(self.form)
            if self.app.clobber:
                self.app.record[self.app.clobber] = ""
        self.screen = "Member saved. " + " ".join(self.form.values())

    def screen_text(self) -> str:
        return self.screen

    def is_submit_control(self, target: str) -> bool:
        return target == "#save"

    def reopen_text(self, params: dict[str, Any]) -> dict[str, str]:
        with self.app.lock:
            return dict(self.app.record)

    def read_reopened(
        self, params: dict[str, Any], fields: dict[str, str | None]
    ) -> dict[str, str]:
        with self.app.lock:
            return {k: v for k, v in self.app.record.items() if k in fields}


class EditAgent:
    def act(self, observation: Any, task: Any, history: list[Any]) -> dict[str, Any]:
        plan = [
            {"type": "fill", "target": "#email", "value": task["params"]["email"]},
            {"type": "submit", "target": "#save"},
            {"type": "done"},
        ]
        return plan[len(history)]


def _edit_compiler(tmp_path: Path, **kw: Any) -> Any:
    return auto_compile(
        EditAgent(),
        workflow_id="edit-member",
        app="members",
        cache_dir=tmp_path,
        signing_key=Ed25519PrivateKey.generate(),
        settle_options=FAST_SETTLE,
        lease_poll_s=0.01,
        lease_wait_s=2.0,
        key=("member_id",),
        **kw,
    )


@pytest.fixture(autouse=True)
def _local_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENADAPT_LEASE_URL", raising=False)


PARAMS = {"member_id": "M-0001", "email": "new@example.org"}


def test_watch_fields_pass_when_siblings_are_unchanged(tmp_path: Path) -> None:
    app = EditApp()
    result = _edit_compiler(tmp_path, watch_fields=("#plan", "#phone")).run(
        EditDriver(app), PARAMS
    )
    assert result.outcome is AutoRunOutcome.VERIFIED, result.reason


def test_watch_fields_stop_a_save_that_clobbered_a_sibling(tmp_path: Path) -> None:
    app = EditApp(clobber="#plan")
    result = _edit_compiler(tmp_path, watch_fields=("#plan", "#phone")).run(
        EditDriver(app), PARAMS
    )
    assert result.outcome is AutoRunOutcome.STOPPED
    assert "SIBLING_FIELD_MUTATED" in result.reason and "#plan" in result.reason
    assert result.receipt.checked_how == "reopened"


def test_without_watch_fields_the_clobber_goes_unseen(tmp_path: Path) -> None:
    """The gap the lens closes: the written field alone checks out."""
    app = EditApp(clobber="#plan")
    result = _edit_compiler(tmp_path).run(EditDriver(app), PARAMS)
    assert result.outcome is AutoRunOutcome.VERIFIED


def test_watch_fields_need_a_driver_that_can_reopen(tmp_path: Path) -> None:
    class NoReopen(EditDriver):
        can_reopen = False

    app = EditApp()
    result = _edit_compiler(
        tmp_path, watch_fields=("#plan",), require_reopen=False
    ).run(NoReopen(app), PARAMS)
    assert result.outcome is AutoRunOutcome.STOPPED
    assert "nothing was done" in result.reason
    assert app.record["#email"] == "old@example.org"


class LyingAgent(ReadingAgent):
    """Claims a save that the store did not apply, and reads back what it
    was asked to write."""

    def read_reopened(self, fields: Any) -> dict[str, str]:
        seen = self.record.read(fields)
        if "Dose" in seen:
            seen["Dose"] = "5"
        return seen


def test_agent_reader_cannot_certify_an_unapplied_save() -> None:
    record = Record(drop=True)
    receipts = _drive(
        openadapt.wrap(LyingAgent(record), signing_key=False, pinned=PINNED)
    )
    assert record.fields["Dose"] == "1"
    assert receipts and all(r.outcome != "VERIFIED" for r in receipts)
    assert all(r.check_source != "harness_reopen" for r in receipts)


def test_a_mismatch_stands_until_a_reopen_reads_the_record_corrected() -> None:
    """The first DONE reopens the record and sees the old dose. On later
    turns the reader raises and a caller's verifier passes: the commit stays
    unverified, because nothing has read the record corrected."""
    from openadapt.simplex_transducer import SagaState

    record = Record(drop=True)
    state = {"refuted": False}

    def reader(fields: Any) -> dict[str, str]:
        if state["refuted"]:
            raise RuntimeError("tab crashed")
        seen = record.read(fields)
        if fields is not None and seen.get("Dose") == "1":
            state["refuted"] = True
        return seen

    observer = _Observer()
    wrapped = openadapt.wrap(
        Agent(record),
        signing_key=False,
        pinned=PINNED,
        reopen_check=reader,
        rung2_verifier=_rung2(observer),
        fetch_observer=observer,
    )
    receipts = _drive(wrapped, turns=6)
    assert state["refuted"]
    assert receipts and all(r.outcome != "VERIFIED" for r in receipts)
    entry = wrapped.wal.get("r", "t", 1)
    assert entry is not None and entry.state is not SagaState.VERIFIED
    # A later reopen that reads the record corrected lifts the veto.
    record.fields["Dose"] = "5"
    state["refuted"] = False
    record.drop = False
    later = _drive(wrapped, turns=2)
    assert later[-1].outcome == "VERIFIED", later[-1].reason


def test_declared_identity_field_that_is_ambiguous_does_not_identify() -> None:
    two = {"Name": "Delta Co", "name": "Echo Co", "Dose": "5"}
    check = CarefulReopenCheck(
        lambda _f: two, watch_siblings=False, identity_fields=("Name",)
    )
    outcome = check.check({"Dose": "5"}, identity={"record": "Delta Co"})
    assert outcome.status is ReopenStatus.CANNOT_SEE
    assert "more than one field" in outcome.reason


def test_reissue_after_a_same_session_reload_says_reopened() -> None:
    """A verifier whose evidence is a reload in the agent's own session
    reconciled the commit: the ledger, and the VERIFIED re-issued from it,
    say ``reopened``, not ``separate_session``."""
    from openadapt.transducer_fresh_view import FreshView, SaveEvidenceVerdict

    wrapped = openadapt.wrap(Agent(Record()), signing_key=False)
    wrapped.act({"url": "https://app.test/record"}, _task())  # the save
    state = wrapped.get_state("r", "t")
    wrapped._record_save_evidence(
        state,
        SaveEvidenceVerdict(True, "reload", FreshView("server_reload", ("GET",))),
    )
    assert wrapped._mark_verified(
        state, 1, tier=1, check_source="caller_verifier", strength="independent_session"
    )
    recorded = state.fact_ledger.verified_commit()
    assert recorded is not None and recorded.check_level == "reopened"
    receipt = wrapped._facts.verified_commit_hold(state, 1)
    assert receipt is not None and receipt.check_level == "reopened"


class FlakyReopenDriver(EditDriver):
    """The first reopened read shows the new email and a cleared plan; later
    reads are stale (old email, plan intact)."""

    def __init__(self, app: EditApp) -> None:
        super().__init__(app)
        self.saved = False
        self.post_reads = 0

    def click(self, target: str) -> None:
        super().click(target)
        self.saved = True

    def read_reopened(
        self, params: dict[str, Any], fields: dict[str, str | None]
    ) -> dict[str, str]:
        if not self.saved:
            return super().read_reopened(params, fields)
        self.post_reads += 1
        if self.post_reads == 1:
            view = {**self.app.record, "#plan": ""}
        else:
            view = {**self.app.record, "#email": "old@example.org", "#plan": "Gold"}
        return {k: v for k, v in view.items() if k in fields}


def test_written_and_watched_fields_are_judged_on_one_read(tmp_path: Path) -> None:
    app = EditApp()
    compiler = _edit_compiler(tmp_path, watch_fields=("#plan", "#phone"))
    first = compiler.run(FlakyReopenDriver(app), PARAMS)
    assert first.outcome is not AutoRunOutcome.VERIFIED, first.reason
    again = compiler.run(FlakyReopenDriver(app), PARAMS)
    assert again.outcome not in (
        AutoRunOutcome.DUPLICATE_SKIPPED,
        AutoRunOutcome.VERIFIED,
    ), again.reason


def test_a_clobbering_save_is_held_not_committed(tmp_path: Path) -> None:
    """The lens runs inside the post-save read-back, before the lease is
    committed: the next run finds the record held for a person, not done."""
    app = EditApp(clobber="#plan")
    compiler = _edit_compiler(tmp_path, watch_fields=("#plan", "#phone"))
    first = compiler.run(EditDriver(app), PARAMS)
    assert first.outcome is AutoRunOutcome.STOPPED
    assert "SIBLING_FIELD_MUTATED" in first.reason
    assert first.receipt.checked_how == "reopened"
    second = compiler.run(EditDriver(app), PARAMS)
    assert second.outcome not in (
        AutoRunOutcome.DUPLICATE_SKIPPED,
        AutoRunOutcome.VERIFIED,
    ), second.reason
    assert "held" in second.reason


def test_watch_fields_warm_run_holds_a_clobbering_save(tmp_path: Path) -> None:
    app = EditApp()
    compiler = _edit_compiler(tmp_path, watch_fields=("#plan", "#phone"))
    assert compiler.run(EditDriver(app), PARAMS).outcome is AutoRunOutcome.VERIFIED
    app.clobber = "#phone"
    warm = compiler.run(
        EditDriver(app), {"member_id": "M-0002", "email": "newer@example.org"}
    )
    assert warm.mode == "warm" and warm.outcome is AutoRunOutcome.STOPPED
    assert "#phone" in warm.reason
    again = compiler.run(
        EditDriver(app), {"member_id": "M-0002", "email": "newer@example.org"}
    )
    assert again.outcome not in (
        AutoRunOutcome.DUPLICATE_SKIPPED,
        AutoRunOutcome.VERIFIED,
    ), again.reason


def test_reopen_url_refuses_dot_segments_and_empty_ids() -> None:
    from openadapt.auto_compile import PlaywrightDriver

    class Page:
        context = None

    driver = PlaywrightDriver(Page(), reopen_url="https://h/records/{record_id}")
    for bad in (".", "..", ""):
        with pytest.raises(ValueError, match="dot segment"):
            driver._reopen_address({"record_id": bad})
    assert driver._reopen_address({"record_id": "R-1", "unused": ".."}) == (
        "https://h/records/R-1"
    )
    assert driver._reopen_address({"record_id": "..."}) == "https://h/records/..."


def test_reopen_refuses_an_error_page_or_a_redirect_off_the_record() -> None:
    """A reopened tab that answered 404 or landed on another route is not
    the record: the reader raises, and the check can't verify."""
    from openadapt.auto_compile import PlaywrightDriver

    class Response:
        def __init__(self, status: int) -> None:
            self.status = status

    class Tab:
        def __init__(self, status: int, final: str | None) -> None:
            self.status, self.final = status, final
            self.url = ""

        def goto(self, url: str, timeout: float) -> Any:
            self.url = self.final or url
            return Response(self.status)

        def locator(self, sel: str) -> Any:
            raise AssertionError("fields must not be read off the wrong page")

        def inner_text(self, sel: str, timeout: float) -> str:
            return "Dose 5"

        def close(self) -> None:
            pass

    def page(status: int, final: str | None = None) -> Any:
        class Context:
            def new_page(self) -> Any:
                return Tab(status, final)

        class Page:
            context = Context()

        return Page()

    url = "https://h/records/{record_id}"
    for status, final in (
        (404, None),
        (200, "https://h/login?next=/records/R-1"),
        (200, "https://h/records/R-1?id=R-2"),
    ):
        driver = PlaywrightDriver(page(status, final), reopen_url=url)
        with pytest.raises(RuntimeError):
            driver.read_reopened({"record_id": "R-1"}, {"#dose": None})
        with pytest.raises(RuntimeError):
            driver.reopen_text({"record_id": "R-1"})
        check = CarefulReopenCheck.from_page(
            page(status, final),
            reopen_url=url,
            fields={"Dose": "#dose"},
            params={"record_id": "R-1"},
            watch_siblings=False,
        )
        assert check.check({"Dose": "5"}).status is ReopenStatus.CANNOT_SEE


# ---------------------------------------------------------------------------
# CarefulReopenCheck.from_page over a real browser
# ---------------------------------------------------------------------------


def test_from_page_reopens_in_a_new_tab_and_reads_each_field() -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    record = {"dose": "1", "status": "Active", "vip": "checked"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = (
                "<html><body><h1>Record R-1</h1>"
                f'<input id="dose" value="{record["dose"]}">'
                f'<span id="status">{record["status"]}</span>'
                f'<input type="checkbox" id="vip" value="yes" {record["vip"]}>'
                "<p>Help: dose is usually 5</p></body></html>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with sync_api.sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception as exc:  # pragma: no cover - no browser installed
                pytest.skip(f"chromium not available: {exc}")
            page = browser.new_context().new_page()
            page.goto(base + "/")
            check = CarefulReopenCheck.from_page(
                page,
                reopen_url=base + "/record/{record_id}",
                # Lower-case names: the instruction's "Dose" still finds them.
                fields={"dose": "#dose", "status": "#status", "vip": "#vip"},
                params={"record_id": "R-1"},
            )
            before = check.capture_before(("Dose",))
            assert isinstance(before, LensSnapshot)
            assert before.sibling_keys == {"status", "vip"}

            record["dose"] = "5"
            ok = check.check({"Dose": "5"}, before=before)
            assert ok.status is ReopenStatus.VERIFIED, ok.reason

            # The help text says 5, but the field holds 50: field by field,
            # page text never counts.
            record["dose"] = "50"
            assert check.check({"Dose": "5"}).status is ReopenStatus.MISMATCH

            record["dose"], record["status"] = "5", "Inactive"
            bad = check.check({"Dose": "5"}, before=before)
            assert bad.status is ReopenStatus.MISMATCH
            assert bad.lens is not None and bad.lens.mutated_siblings == ("status",)

            # A checkbox keeps its value attribute when the save unticks it:
            # its state is read from ``checked``.
            record["status"], record["vip"] = "Active", ""
            flipped = check.check({"Dose": "5"}, before=before)
            assert flipped.status is ReopenStatus.MISMATCH
            assert flipped.lens is not None
            assert flipped.lens.mutated_siblings == ("vip",)
            # The new tabs were closed again.
            assert len(page.context.pages) == 1
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
