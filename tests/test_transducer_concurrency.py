"""Tests for ``openadapt.transducer_concurrency``: shared work lease and settle."""

from __future__ import annotations

import multiprocessing
import os
import random
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

import openadapt
from openadapt.simplex_transducer import (
    SimplexTransducer,
    SupervisorConfig,
    TransducerAction,
)
from openadapt.transducer_concurrency import (
    BoundedSettleAndReconcile,
    ClaimDecision,
    LeaseState,
    ReadBack,
    SettleOutcome,
    SettleResult,
    SharedWorkLease,
    SubmitStatus,
    canonical_item_key,
    work_item_for,
)
from openadapt.transducer_fact_ledger import FormCommitLatch

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _app_db(path: Path) -> None:
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE IF NOT EXISTS saved (item_key TEXT, worker TEXT)")
    con.commit()
    con.close()


def _app_save(path: Path, item_key: str, worker: str) -> None:
    con = sqlite3.connect(str(path), timeout=30)
    con.execute("INSERT INTO saved VALUES (?, ?)", (item_key, worker))
    con.commit()
    con.close()


def _app_counts(path: Path) -> dict[str, int]:
    con = sqlite3.connect(str(path))
    rows = con.execute(
        "SELECT item_key, COUNT(*) FROM saved GROUP BY item_key"
    ).fetchall()
    con.close()
    return {str(k): int(n) for k, n in rows}


def _race_worker(
    lease_path: str,
    app_path: str,
    worker: str,
    items: list[str],
    barrier: Any,
    results: Any,
) -> None:
    """Claim every item; save and commit only the ones this worker won."""
    lease = SharedWorkLease(lease_path, worker_id=worker, ttl_s=60)
    order = list(items)
    random.Random(worker).shuffle(order)
    barrier.wait()
    for item in order:
        claim = lease.claim("app", item)
        if claim.granted:
            _app_save(Path(app_path), item, worker)
            if not lease.commit(claim):
                results.put((worker, item, "commit_lost"))
                continue
            results.put((worker, item, "won"))
        else:
            results.put((worker, item, claim.decision.value))


def _crash_worker(lease_path: str, ready: Any) -> None:
    """Claim the item, then die without committing or releasing."""
    lease = SharedWorkLease(lease_path, worker_id="crasher", ttl_s=0.5)
    claim = lease.claim("app", "item-1")
    ready.put(claim.granted)
    # Flush the queue's feeder thread; os._exit skips all cleanup.
    ready.close()
    ready.join_thread()
    os._exit(1)


@dataclass
class _SlowApp:
    """A form endpoint whose save lands after a number of read-backs.

    ``drop_ack`` makes ``submit`` raise ``TimeoutError`` after the server has
    accepted the request, the way a proxy timeout or dropped response does.
    ``lands_after_reads`` is how many post-submit read-backs pass before the
    record is visible (an async background save). None means it never lands.
    """

    drop_ack: bool = True
    lands_after_reads: int | None = 3
    records: list[str] = field(default_factory=list)
    submits: int = 0
    reads_after_submit: int = 0
    _queued: list[str] = field(default_factory=list)

    def submit(self, item_key: str) -> Any:
        self.submits += 1
        self._queued.append(item_key)
        if self.lands_after_reads == 0:
            self.records.extend(self._queued)
            self._queued.clear()
        if self.drop_ack:
            raise TimeoutError("proxy timed out waiting for the response")
        return {"status": 200}

    def read_back(self, item_key: str) -> ReadBack:
        if self.submits:
            self.reads_after_submit += 1
            if (
                self.lands_after_reads is not None
                and self.reads_after_submit >= self.lands_after_reads
                and self._queued
            ):
                self.records.extend(self._queued)
                self._queued.clear()
        return ReadBack.PRESENT if item_key in self.records else ReadBack.ABSENT


# ---------------------------------------------------------------------------
# canonical keys
# ---------------------------------------------------------------------------


def test_canonical_item_key_normalizes_spacing_case_and_width() -> None:
    assert canonical_item_key("  Claim  ", "ABC 123") == "claim|abc 123"
    assert canonical_item_key("Ｃｌａｉｍ", None, "", "x") == "claim|x"


def test_work_item_for_reads_task_raw_config_and_observation() -> None:
    assert work_item_for({"work_item_key": " A-1 ", "app": "Portal"}) == (
        "portal",
        "a-1",
    )

    @dataclass
    class _Task:
        task_id: str
        domain: str
        raw_config: dict[str, Any]

    task = _Task("t", "Billing", {"item_key": "INV 9"})
    assert work_item_for(task) == ("billing", "inv 9")
    assert work_item_for({}, {"raw_observation": {"item_key": "z"}}) == ("", "z")
    assert work_item_for({"task_id": "t"}) is None


# ---------------------------------------------------------------------------
# SharedWorkLease
# ---------------------------------------------------------------------------


def test_lease_uses_sqlite_wal_mode(tmp_path: Path) -> None:
    lease = SharedWorkLease(tmp_path / "lease.db")
    con = sqlite3.connect(str(lease.path))
    assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    con.close()


def test_lease_lifecycle_claim_wait_commit_skip(tmp_path: Path) -> None:
    clock = _Clock()
    a = SharedWorkLease(tmp_path / "l.db", worker_id="a", ttl_s=10, clock=clock)
    b = SharedWorkLease(tmp_path / "l.db", worker_id="b", ttl_s=10, clock=clock)

    ca = a.claim("app", "k")
    assert ca.decision is ClaimDecision.GRANTED and ca.fence == 1
    cb = b.claim("app", "k")
    assert cb.decision is ClaimDecision.WAIT
    assert cb.record is not None and cb.record.holder == "a"
    # The same worker does not get a second claim on a live item either.
    assert a.claim("app", "k").decision is ClaimDecision.WAIT

    assert a.commit(ca) is True
    assert a.commit(ca) is False  # already terminal
    assert b.claim("app", "k").decision is ClaimDecision.SKIP_COMMITTED
    clock.now += 10_000  # COMMITTED never expires
    assert b.claim("app", "k").decision is ClaimDecision.SKIP_COMMITTED
    rec = b.status("app", "k")
    assert rec is not None and rec.state is LeaseState.COMMITTED


def test_lease_release_lets_another_worker_claim(tmp_path: Path) -> None:
    a = SharedWorkLease(tmp_path / "l.db", worker_id="a")
    b = SharedWorkLease(tmp_path / "l.db", worker_id="b")
    ca = a.claim("app", "k")
    assert a.release(ca) is True
    cb = b.claim("app", "k")
    assert cb.decision is ClaimDecision.GRANTED and cb.fence == 2
    assert a.heartbeat(ca) is False


def test_ttl_expiry_takeover_after_crashed_holder_and_fence_rejects_zombie(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    a = SharedWorkLease(tmp_path / "l.db", worker_id="a", ttl_s=10, clock=clock)
    b = SharedWorkLease(tmp_path / "l.db", worker_id="b", ttl_s=10, clock=clock)
    ca = a.claim("app", "k")
    clock.now += 5
    assert a.heartbeat(ca) is True  # renewed to t+15
    clock.now += 9
    assert b.claim("app", "k").decision is ClaimDecision.WAIT
    # "a" crashes: no more heartbeats. Its TTL passes.
    clock.now += 2
    cb = b.claim("app", "k")
    assert cb.decision is ClaimDecision.TAKEOVER
    assert cb.previous_holder == "a" and cb.fence == ca.fence + 1
    # "a" wakes up: every write on its stale claim is refused.
    assert a.heartbeat(ca) is False
    assert a.commit(ca) is False
    assert a.release(ca) is False
    assert b.commit(cb) is True
    rec = a.status("app", "k")
    assert rec is not None and rec.holder == "b" and rec.state is LeaseState.COMMITTED


def test_ttl_takeover_after_real_process_crash(tmp_path: Path) -> None:
    path = str(tmp_path / "l.db")
    SharedWorkLease(path)
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Queue()
    proc = ctx.Process(target=_crash_worker, args=(path, ready))
    proc.start()
    assert ready.get(timeout=60) is True
    proc.join(timeout=60)
    assert proc.exitcode == 1

    survivor = SharedWorkLease(path, worker_id="survivor", ttl_s=5)
    assert survivor.claim("app", "item-1").decision is ClaimDecision.WAIT
    rec = survivor.wait("app", "item-1", timeout_s=10, poll_s=0.05)
    assert rec is not None and rec.expires_at <= time.time()
    claim = survivor.claim("app", "item-1")
    assert claim.decision is ClaimDecision.TAKEOVER
    assert claim.previous_holder == "crasher"
    assert survivor.commit(claim) is True


def test_race_processes_exactly_one_winner_per_item_zero_duplicates(
    tmp_path: Path,
) -> None:
    lease_path = tmp_path / "lease.db"
    app_path = tmp_path / "app.db"
    SharedWorkLease(lease_path)
    _app_db(app_path)
    items = [f"item-{i}" for i in range(6)]
    n_workers = 8
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(n_workers)
    results = ctx.Queue()
    procs = [
        ctx.Process(
            target=_race_worker,
            args=(str(lease_path), str(app_path), f"p{i}", items, barrier, results),
        )
        for i in range(n_workers)
    ]
    for p in procs:
        p.start()
    got = [results.get(timeout=120) for _ in range(n_workers * len(items))]
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0

    for item in items:
        outcomes = [o for _, i, o in got if i == item]
        assert outcomes.count("won") == 1, (item, outcomes)
        assert "commit_lost" not in outcomes
        assert set(outcomes) <= {"won", "WAIT", "SKIP_COMMITTED"}
    assert _app_counts(app_path) == {item: 1 for item in items}
    lease = SharedWorkLease(lease_path)
    assert [r.state for r in lease.records()] == [LeaseState.COMMITTED] * len(items)


def test_race_threads_exactly_one_winner(tmp_path: Path) -> None:
    lease_path = tmp_path / "lease.db"
    app_path = tmp_path / "app.db"
    SharedWorkLease(lease_path)
    _app_db(app_path)
    n_workers = 16
    barrier = threading.Barrier(n_workers)
    out: list[tuple[str, str, str]] = []
    out_lock = threading.Lock()

    class _Q:
        def put(self, row: tuple[str, str, str]) -> None:
            with out_lock:
                out.append(row)

    threads = [
        threading.Thread(
            target=_race_worker,
            args=(str(lease_path), str(app_path), f"t{i}", ["same"], barrier, _Q()),
        )
        for i in range(n_workers)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert [o for _, _, o in out].count("won") == 1
    assert _app_counts(app_path) == {"same": 1}


def test_keep_alive_renews_and_reports_loss(tmp_path: Path) -> None:
    a = SharedWorkLease(tmp_path / "l.db", worker_id="a", ttl_s=0.3)
    b = SharedWorkLease(tmp_path / "l.db", worker_id="b", ttl_s=0.3)
    claim = a.claim("app", "k")
    with a.keep_alive(claim, interval_s=0.05) as lost:
        time.sleep(0.6)
        assert b.claim("app", "k").decision is ClaimDecision.WAIT
        assert not lost.is_set()
        a.resolve("app", "k", committed=False)
        time.sleep(0.2)
        assert lost.is_set()


# ---------------------------------------------------------------------------
# BoundedSettleAndReconcile
# ---------------------------------------------------------------------------


def _settler(app: _SlowApp, clock: _Clock, **kw: Any) -> BoundedSettleAndReconcile:
    return BoundedSettleAndReconcile(
        read_back=lambda: app.read_back("k"),
        sleep=clock.sleep,
        clock=clock,
        **kw,
    )


def test_dropped_ack_reconciles_after_backoff_polls_with_zero_duplicates(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    app = _SlowApp(drop_ack=True, lands_after_reads=3)
    lease = SharedWorkLease(tmp_path / "l.db", worker_id="a", clock=clock)
    other = SharedWorkLease(tmp_path / "l.db", worker_id="b", clock=clock)
    settle = _settler(app, clock)
    during: list[Any] = []

    def _sleep(seconds: float) -> None:
        # While settling: a second attempt here, and another worker, must not
        # get to submit again.
        during.append(settle.run(lambda: app.submit("k"), app="app", item_key="k"))
        during.append(other.claim("app", "k").decision)
        clock.sleep(seconds)

    settle.sleep = _sleep
    result = settle.run(lambda: app.submit("k"), app="app", item_key="k", lease=lease)

    assert result.outcome is SettleOutcome.COMMITTED
    assert result.submit_status is SubmitStatus.UNKNOWN
    assert result.submits == 1 and app.submits == 1
    assert result.read_backs == (ReadBack.ABSENT, ReadBack.ABSENT, ReadBack.PRESENT)
    assert result.delays == (1.0, 2.0, 4.0)
    assert result.lease_committed is True
    assert app.records == ["k"]
    assert all(
        r.outcome is SettleOutcome.BLOCKED for r in during if hasattr(r, "outcome")
    )
    assert ClaimDecision.HELD_UNCERTAIN in during
    rec = lease.status("app", "k")
    assert rec is not None and rec.state is LeaseState.COMMITTED and not rec.uncertain

    # A later attempt by either worker skips without submitting.
    again = settle.run(lambda: app.submit("k"), app="app", item_key="k", lease=other)
    assert again.outcome is SettleOutcome.ALREADY_COMMITTED and again.submits == 0
    assert app.submits == 1 and app.records == ["k"]


def test_async_background_save_after_two_polls_with_ack() -> None:
    clock = _Clock()
    app = _SlowApp(drop_ack=False, lands_after_reads=2)
    result = _settler(app, clock).run(lambda: app.submit("k"), app="app", item_key="k")
    assert result.outcome is SettleOutcome.COMMITTED
    assert result.submit_status is SubmitStatus.ACKED
    assert result.read_backs == (ReadBack.ABSENT, ReadBack.PRESENT)
    assert app.records == ["k"] and app.submits == 1


def test_no_record_within_budget_returns_completed_unverified_and_blocks_resubmit(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    # The save lands, but only after the settle budget: a retry would duplicate.
    app = _SlowApp(drop_ack=True, lands_after_reads=None)
    lease = SharedWorkLease(tmp_path / "l.db", worker_id="a", ttl_s=10, clock=clock)
    other = SharedWorkLease(tmp_path / "l.db", worker_id="b", ttl_s=10, clock=clock)
    settle = _settler(app, clock, max_polls=4, budget_s=10.0)

    result = settle.run(lambda: app.submit("k"), app="app", item_key="k", lease=lease)
    assert result.outcome is SettleOutcome.COMPLETED_UNVERIFIED
    assert result.submits == 1
    # 1 + 2 + 4 = 7 s fits a 10 s budget; the next 8 s wait would not.
    assert result.delays == (1.0, 2.0, 4.0)
    assert result.read_backs == (ReadBack.ABSENT,) * 3
    assert ("app", "k") in settle.unverified()

    # Same process: blocked. Other worker: held, even long after the TTL.
    blocked = settle.run(lambda: app.submit("k"), app="app", item_key="k")
    assert blocked.outcome is SettleOutcome.BLOCKED
    clock.now += 3600
    assert other.claim("app", "k").decision is ClaimDecision.HELD_UNCERTAIN
    fresh = _settler(app, clock)
    held = fresh.run(lambda: app.submit("k"), app="app", item_key="k", lease=other)
    assert held.outcome is SettleOutcome.WAIT
    assert lease.release(result.claim) is False  # type: ignore[arg-type]

    # The slow save finally lands; a person resolves the item.
    app.records.append("k")
    assert lease.resolve("app", "k", committed=True, note="seen by operator")
    assert other.claim("app", "k").decision is ClaimDecision.SKIP_COMMITTED
    assert app.submits == 1 and app.records.count("k") == 1


def test_not_sent_is_retry_safe_and_releases_lease(tmp_path: Path) -> None:
    clock = _Clock()
    lease = SharedWorkLease(tmp_path / "l.db", worker_id="a", clock=clock)
    other = SharedWorkLease(tmp_path / "l.db", worker_id="b", clock=clock)
    calls: list[int] = []

    def _refused() -> None:
        calls.append(1)
        raise ConnectionRefusedError("connection refused")

    settle = BoundedSettleAndReconcile(
        read_back=lambda: ReadBack.ABSENT, sleep=clock.sleep, clock=clock
    )
    result = settle.run(_refused, app="app", item_key="k", lease=lease)
    assert result.outcome is SettleOutcome.RETRY_SAFE
    assert result.read_backs == () and calls == [1]
    assert other.claim("app", "k").decision is ClaimDecision.GRANTED


def test_absent_is_final_retry_safe_only_when_every_poll_is_absent() -> None:
    clock = _Clock()
    seq = iter([ReadBack.ABSENT, ReadBack.ABSENT, ReadBack.ABSENT, ReadBack.ABSENT])
    settle = BoundedSettleAndReconcile(
        read_back=lambda: next(seq),
        max_polls=3,
        absent_is_final=True,
        sleep=clock.sleep,
        clock=clock,
    )
    r = settle.run(lambda: SubmitStatus.UNKNOWN, app="a", item_key="k")
    assert r.outcome is SettleOutcome.RETRY_SAFE

    unknown = iter([ReadBack.ABSENT, ReadBack.ABSENT, ReadBack.UNKNOWN, None])
    settle2 = BoundedSettleAndReconcile(
        read_back=lambda: next(unknown),
        max_polls=3,
        absent_is_final=True,
        sleep=clock.sleep,
        clock=clock,
    )
    r2 = settle2.run(lambda: SubmitStatus.UNKNOWN, app="a", item_key="k")
    assert r2.outcome is SettleOutcome.COMPLETED_UNVERIFIED


def test_absent_is_final_release_is_fenced_against_stale_holder(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    a = SharedWorkLease(tmp_path / "l.db", worker_id="a", ttl_s=10, clock=clock)
    b = SharedWorkLease(tmp_path / "l.db", worker_id="b", ttl_s=10, clock=clock)

    # Normal case: the holder's own claim is released and can be claimed again.
    settle = BoundedSettleAndReconcile(
        read_back=lambda: ReadBack.ABSENT,
        max_polls=2,
        absent_is_final=True,
        check_before_submit=False,
        sleep=clock.sleep,
        clock=clock,
    )
    ok = settle.run(lambda: SubmitStatus.UNKNOWN, app="app", item_key="k1", lease=a)
    assert ok.outcome is SettleOutcome.RETRY_SAFE
    assert b.claim("app", "k1").decision is ClaimDecision.GRANTED

    # Stale holder: "a" tries to settle on a claim that "b" took over meanwhile.
    stale = a.claim("app", "k2")
    clock.now += 11
    fresh = b.claim("app", "k2")
    assert fresh.decision is ClaimDecision.TAKEOVER
    sent: list[int] = []

    def _submit() -> SubmitStatus:
        sent.append(1)
        return SubmitStatus.UNKNOWN

    result = settle.run(_submit, app="app", item_key="k2", lease=a, claim=stale)
    assert result.outcome is SettleOutcome.WAIT
    assert sent == []  # no second submit
    assert a.release(stale, even_if_uncertain=True) is False
    rec = b.status("app", "k2")
    assert rec is not None and rec.holder == "b" and rec.state is LeaseState.PENDING
    assert b.commit(fresh) is True


def test_acked_submit_is_held_while_settling_so_a_crash_cannot_be_taken_over(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    a = SharedWorkLease(tmp_path / "l.db", worker_id="a", ttl_s=10, clock=clock)
    b = SharedWorkLease(tmp_path / "l.db", worker_id="b", ttl_s=10, clock=clock)
    seen: list[ClaimDecision] = []

    def _crash_during_settle(seconds: float) -> None:
        clock.now += 3600  # the holder stalls far past its TTL
        seen.append(b.claim("app", "k").decision)
        raise KeyboardInterrupt  # and dies

    settle = BoundedSettleAndReconcile(
        read_back=lambda: ReadBack.ABSENT,
        check_before_submit=False,
        sleep=_crash_during_settle,
        clock=clock,
    )
    with pytest.raises(KeyboardInterrupt):
        settle.run(lambda: {"status": 200}, app="app", item_key="k", lease=a)
    assert seen == [ClaimDecision.HELD_UNCERTAIN]
    assert b.claim("app", "k").decision is ClaimDecision.HELD_UNCERTAIN


def test_unknown_read_backs_never_mean_retry() -> None:
    clock = _Clock()

    def _broken() -> ReadBack:
        raise RuntimeError("page did not load")

    settle = BoundedSettleAndReconcile(
        read_back=_broken,
        absent_is_final=True,
        check_before_submit=False,
        sleep=clock.sleep,
        clock=clock,
    )
    r = settle.run(lambda: SubmitStatus.UNKNOWN, app="a", item_key="k")
    assert r.outcome is SettleOutcome.COMPLETED_UNVERIFIED
    assert set(r.read_backs) == {ReadBack.UNKNOWN}


@pytest.mark.parametrize("outcome", ["unknown", "none", "raises"])
def test_unconfirmed_absence_before_submit_sends_nothing(
    tmp_path: Path, outcome: str
) -> None:
    clock = _Clock()
    lease = SharedWorkLease(tmp_path / "l.db", worker_id="a", clock=clock)
    other = SharedWorkLease(tmp_path / "l.db", worker_id="b", clock=clock)
    calls: list[int] = []

    def _read() -> ReadBack | None:
        if outcome == "raises":
            raise RuntimeError("403 forbidden")
        return ReadBack.UNKNOWN if outcome == "unknown" else None

    settle = BoundedSettleAndReconcile(read_back=_read, sleep=clock.sleep, clock=clock)
    r = settle.run(lambda: calls.append(1), app="app", item_key="k", lease=lease)
    assert r.outcome is SettleOutcome.UNCHECKED
    assert r.submits == 0 and calls == []
    assert r.read_backs == (ReadBack.UNKNOWN,)
    # Nothing was sent, so the item is free for a later, checkable attempt.
    assert other.claim("app", "k").decision is ClaimDecision.GRANTED


def test_submit_outlasting_ttl_cannot_be_taken_over(tmp_path: Path) -> None:
    clock = _Clock()
    lease_a = SharedWorkLease(tmp_path / "l.db", worker_id="a", ttl_s=10, clock=clock)
    lease_b = SharedWorkLease(tmp_path / "l.db", worker_id="b", ttl_s=10, clock=clock)
    b_sent: list[int] = []
    b_results: list[SettleResult] = []
    settle_b = BoundedSettleAndReconcile(
        read_back=lambda: ReadBack.ABSENT, sleep=clock.sleep, clock=clock
    )

    def _slow_submit() -> None:
        clock.now += 11  # the send outlasts A's TTL
        b_results.append(
            settle_b.run(
                lambda: b_sent.append(1), app="app", item_key="k", lease=lease_b
            )
        )

    settle_a = BoundedSettleAndReconcile(
        read_back=lambda: ReadBack.ABSENT, sleep=clock.sleep, clock=clock
    )
    r = settle_a.run(_slow_submit, app="app", item_key="k", lease=lease_a)
    assert r.submits == 1
    assert b_sent == []
    assert b_results[0].outcome is SettleOutcome.WAIT
    assert b_results[0].claim is not None
    assert b_results[0].claim.decision is ClaimDecision.HELD_UNCERTAIN


def test_record_already_present_skips_submit(tmp_path: Path) -> None:
    lease = SharedWorkLease(tmp_path / "l.db", worker_id="a")
    calls: list[int] = []
    settle = BoundedSettleAndReconcile(read_back=lambda: True)
    r = settle.run(lambda: calls.append(1), app="a", item_key="k", lease=lease)
    assert r.outcome is SettleOutcome.ALREADY_COMMITTED and calls == []
    assert r.lease_committed is True


def test_settle_latches_form_commit_latch_and_blocks_same_content() -> None:
    clock = _Clock()
    app = _SlowApp(drop_ack=True, lands_after_reads=1)
    latch = FormCommitLatch()
    r = _settler(app, clock).run(
        lambda: app.submit("k"),
        app="app",
        item_key="k",
        latch=latch,
        control_key="notes",
        text="Called patient, left voicemail",
        commit_index=1,
    )
    assert r.outcome is SettleOutcome.COMMITTED
    assert latch.latched_count() == 1
    # A fresh settler (no in-process memory) is still stopped by the latch.
    r2 = _settler(app, clock).run(
        lambda: app.submit("k2"),
        app="app",
        item_key="k2",
        latch=latch,
        control_key="notes",
        text="left voicemail, called patient",
    )
    assert r2.outcome is SettleOutcome.BLOCKED
    assert app.submits == 1


def test_settle_rejects_bad_config() -> None:
    with pytest.raises(ValueError):
        BoundedSettleAndReconcile(read_back=lambda: True, max_polls=0)
    with pytest.raises(ValueError):
        BoundedSettleAndReconcile(read_back=lambda: True, backoff=0.5)


# ---------------------------------------------------------------------------
# SimplexTransducer / openadapt.wrap wiring
# ---------------------------------------------------------------------------


@dataclass
class _Act:
    type: str
    raw_action: dict[str, Any] = field(default_factory=dict)
    is_commit: bool = False


class _Agent:
    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)

    def act(self, observation: Any, task: Any, history: Any = None) -> Any:
        return self.script.pop(0) if self.script else _Act(type="done")


def _save() -> _Act:
    return _Act(type="click", is_commit=True, raw_action={"op": "save"})


def test_transducer_second_worker_waits_then_skips_committed_item(
    tmp_path: Path,
) -> None:
    lease_a = SharedWorkLease(tmp_path / "l.db", worker_id="worker-a")
    lease_b = SharedWorkLease(tmp_path / "l.db", worker_id="worker-b")
    verified = {"a": False}
    worker_a = openadapt.wrap(
        _Agent([_save(), _Act(type="click", raw_action={"nav": 1})]),
        work_lease=lease_a,
        # A bare verdict, not a fresh-view read-back: this covers the lease.
        supervisor_config=SupervisorConfig(require_fresh_view_for_saves=False),
        rung3_verifier=lambda o, t, s: {"verified": verified["a"]},
    )
    worker_b = SimplexTransducer(_Agent([_save(), _save()]), work_lease=lease_b)
    assert isinstance(worker_a, SimplexTransducer)
    task_a = {"run_id": "ra", "task_id": "t", "work_item_key": "INV-7", "app": "erp"}
    task_b = {"run_id": "rb", "task_id": "t", "work_item_key": " inv-7 ", "app": "ERP"}

    a1 = worker_a.act({}, task_a)
    assert a1.is_commit is True

    b1 = worker_b.act({}, task_b)
    assert b1.type == "wait"
    assert b1.raw_action["guard"] == "WORK_LEASE_HELD"
    assert worker_b.wal.get("rb", "t", 1) is None  # nothing recorded as sent

    verified["a"] = True
    worker_a.act({}, task_a)
    rec = lease_a.status("erp", "inv-7")
    assert rec is not None and rec.state is LeaseState.COMMITTED

    b2 = worker_b.act({}, task_b)
    assert isinstance(b2, TransducerAction) and b2.is_abstained
    assert b2.raw_action["trap_code"] == "WORK_ITEM_ALREADY_COMMITTED"


def test_transducer_without_item_key_or_lease_is_unchanged(tmp_path: Path) -> None:
    lease = SharedWorkLease(tmp_path / "l.db")
    t = SimplexTransducer(_Agent([_save()]), work_lease=lease)
    assert t.act({}, {"run_id": "r", "task_id": "t"}).is_commit is True
    assert lease.records() == []
    plain = SimplexTransducer(_Agent([_save()]))
    assert plain.work_lease is None
    assert plain.act({}, {"run_id": "r", "task_id": "t"}).is_commit is True


def test_transducer_heartbeats_held_claim_each_step(tmp_path: Path) -> None:
    clock = _Clock()
    lease = SharedWorkLease(tmp_path / "l.db", worker_id="a", ttl_s=10, clock=clock)
    t = SimplexTransducer(
        _Agent([_save()] + [_Act(type="click")] * 3), work_lease=lease
    )
    task = {"run_id": "r", "task_id": "t", "item_key": "k"}
    t.act({}, task)
    first = lease.status("", "k")
    assert first is not None
    clock.now += 5
    t.act({}, task)
    later = lease.status("", "k")
    assert later is not None and later.expires_at == first.expires_at + 5
    t.reset(run_id="r", task_id="t")
    assert t._lease.claim_for(t.get_state("r", "t")) is None


def test_transducer_stops_releasing_commits_after_claim_is_lost(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    lease_a = SharedWorkLease(tmp_path / "l.db", worker_id="a", ttl_s=10, clock=clock)
    lease_b = SharedWorkLease(tmp_path / "l.db", worker_id="b", ttl_s=10, clock=clock)
    t = SimplexTransducer(_Agent([_save(), _save()]), work_lease=lease_a)
    task = {"run_id": "r", "task_id": "t", "item_key": "k"}
    assert t.act({}, task).is_commit is True

    clock.now += 11
    # The released commit holds the item uncertain, so the TTL alone does not
    # free it; an operator who checked it does, and then another worker wins.
    assert lease_b.claim("", "k").decision is ClaimDecision.HELD_UNCERTAIN
    assert lease_b.resolve("", "k", committed=False) is True
    assert lease_b.claim("", "k").decision is ClaimDecision.GRANTED

    second = t.act({}, task)
    assert isinstance(second, TransducerAction) and second.is_abstained
    assert second.raw_action["trap_code"] == "WORK_LEASE_LOST"


def _transducer_crash_worker(lease_path: str, ready: Any) -> None:
    """Release one commit through the lease gate, then die before it is verified."""
    lease = SharedWorkLease(lease_path, worker_id="crasher", ttl_s=0.5)
    t = SimplexTransducer(_Agent([_save()]), work_lease=lease)
    action = t.act({}, {"run_id": "r", "task_id": "t", "item_key": "INV-9"})
    ready.put(bool(action.is_commit))
    ready.close()
    ready.join_thread()
    os._exit(1)


def test_commit_released_then_crash_blocks_second_worker_after_ttl(
    tmp_path: Path,
) -> None:
    path = str(tmp_path / "l.db")
    SharedWorkLease(path)
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Queue()
    proc = ctx.Process(target=_transducer_crash_worker, args=(path, ready))
    proc.start()
    assert ready.get(timeout=60) is True
    proc.join(timeout=60)
    assert proc.exitcode == 1

    survivor = SharedWorkLease(path, worker_id="survivor", ttl_s=5)
    rec = survivor.status("", "inv-9")
    assert rec is not None and rec.uncertain and rec.note == "commit_in_flight"
    time.sleep(max(0.0, rec.expires_at - time.time()) + 0.1)
    assert survivor.status("", "inv-9").expires_at <= time.time()

    worker_b = SimplexTransducer(_Agent([_save(), _save()]), work_lease=survivor)
    task = {"run_id": "rb", "task_id": "t", "item_key": "inv-9"}
    blocked = worker_b.act({}, task)
    assert blocked.type == "wait"
    assert blocked.raw_action["guard"] == "WORK_LEASE_HELD"
    assert worker_b.wal.get("rb", "t", 1) is None  # nothing sent twice
    assert survivor.claim("", "inv-9").decision is ClaimDecision.HELD_UNCERTAIN

    # A person checks the record and settles it; the item is then skipped.
    assert survivor.resolve("", "inv-9", committed=True) is True
    skipped = worker_b.act({}, task)
    assert skipped.raw_action["trap_code"] == "WORK_ITEM_ALREADY_COMMITTED"


def test_verified_commit_clears_the_reservation(tmp_path: Path) -> None:
    lease = SharedWorkLease(tmp_path / "l.db", worker_id="a")
    verified = {"ok": False}
    t = SimplexTransducer(
        _Agent([_save(), _Act(type="click")]),
        work_lease=lease,
        config=SupervisorConfig(require_fresh_view_for_saves=False),
        rung3_verifier=lambda o, t, s: {"verified": verified["ok"]},
    )
    task = {"run_id": "r", "task_id": "t", "item_key": "k"}
    assert t.act({}, task).is_commit is True
    held = lease.status("", "k")
    assert held is not None and held.uncertain and held.state is LeaseState.PENDING
    verified["ok"] = True
    t.act({}, task)
    done = lease.status("", "k")
    assert done is not None and done.state is LeaseState.COMMITTED
    assert done.uncertain is False


def test_require_work_identity_refuses_unkeyed_commit(tmp_path: Path) -> None:
    lease = SharedWorkLease(tmp_path / "l.db")
    t = SimplexTransducer(
        _Agent([_save()]), work_lease=lease, require_work_identity=True
    )
    refused = t.act({}, {"run_id": "r", "task_id": "t"})
    assert isinstance(refused, TransducerAction) and refused.is_abstained
    assert refused.raw_action["trap_code"] == "WORK_IDENTITY_REQUIRED"
    assert "work identity required for coordinated execution" in (
        refused.raw_action["reason"].lower()
    )
    assert lease.records() == []
    assert t.wal.get("r", "t", 1) is None

    keyed = SimplexTransducer(
        _Agent([_save()]), work_lease=lease, require_work_identity=True
    )
    assert keyed.act({}, {"run_id": "r", "task_id": "t", "item_key": "k"}).is_commit


def test_require_work_identity_needs_a_lease_and_passes_through_wrap(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="needs a work_lease"):
        SimplexTransducer(_Agent([]), require_work_identity=True)
    wrapped = openadapt.wrap(
        _Agent([_save()]),
        work_lease=SharedWorkLease(tmp_path / "l.db"),
        require_work_identity=True,
    )
    assert wrapped.capabilities().require_work_identity is True
    refused = wrapped.act({}, {"run_id": "r", "task_id": "t"})
    assert refused.raw_action["trap_code"] == "WORK_IDENTITY_REQUIRED"


def test_wrap_rejects_work_lease_for_plain_function(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        openadapt.wrap(lambda: 1, work_lease=SharedWorkLease(tmp_path / "l.db"))


def test_lazy_exports() -> None:
    assert openadapt.SharedWorkLease is SharedWorkLease
    assert openadapt.BoundedSettleAndReconcile is BoundedSettleAndReconcile
    assert openadapt.SettleOutcome is SettleOutcome
