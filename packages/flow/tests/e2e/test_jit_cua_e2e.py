"""openadapt_flow.jit end to end, with recorded CUA trajectories and no model.

Each test replays a recorded computer-use trajectory (tests/fixtures/jit/) as
the agent, against MockMed served through its transactional system of record
(``GET /api/db``). It asserts:

* a cache miss runs the agent once and returns a DRAFT that waits for a
  person; the detour stays until explicit review and the typed input is
  proposed as a parameter;
* the draft never admits itself, a second run does not re-run the agent, and
  admission refuses until a named person reviewed it and its canary passed;
* the attended canary ends VERIFIED with an independent read-back on every
  write step;
* after a person admits it, a run with a NEW value replays with zero model
  calls and ends VERIFIED by an independent read of the system of record;
* a run that halts goes to the exception inbox and never calls the agent;
* a trajectory the recording cannot hold produces no candidate.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterator

import pytest

from openadapt_flow.jit import (
    AdmissionError,
    JitResult,
    TaskSignature,
    WebApp,
    compile_agent,
)
from openadapt_flow.jit.recorded import RecordedTrajectoryAgent
from openadapt_flow.mockmed.fault_server import serve
from openadapt_flow.runtime.effects import RestRecordVerifier
from openadapt_flow.tutorial import _http_json, _records
from tests._rest_read_contract_fixtures import mockmed_rest_read_kwargs
from tests._teach_authorization_support import mockmed_note

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "jit"
TASK = TaskSignature(
    "mockmed.add_note",
    "Open the first referral, start a Triage encounter, and save this note: {note}",
    {"note": str},
)
DEMO_NOTE = "Synthetic follow-up in two weeks"
NEW_NOTE = "Recheck knee in ten days"


@pytest.fixture(scope="module")
def mockmed() -> Iterator[str]:
    base, _db, stop = serve()
    yield base.rstrip("/")
    stop()


def _app(base: str, fault: str = "ok") -> WebApp:
    return WebApp(
        url=f"{base}/?fault={fault}&idempotency=demo#tasks",
        record_reader=lambda: _records(base),
        reset=lambda: _http_json(f"{base}/api/reset", method="POST", body={}),
    )


def _verifier(base: str) -> RestRecordVerifier:
    return RestRecordVerifier(
        base,
        **mockmed_rest_read_kwargs(),
        timeout_s=2.0,
        poll_interval_s=0.05,
    )


def _jit(base: str, agent: Any, cache: Path, *, fault: str = "ok", on_halt: Any = None):
    return compile_agent(
        agent,
        task=TASK,
        app=_app(base, fault),
        verifier=_verifier(base),
        policy="clinical-write",
        cache_dir=cache,
        on_halt=on_halt,
        key_dir=cache.parent / "admission-keys",
        on_warning=lambda text: None,
        # A person signed what the exploring agent may do.
        teach_authorization=mockmed_note(
            cache.parent / "admission-keys",
            cache.parent / "teach-authorization",
            TASK.task_id,
            base,
            note=DEMO_NOTE,
            record={"type": "Triage"},
        ),
    )


def _ci_key(key_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A registered admitter key: how a headless run (this test) admits."""

    from openadapt_flow.jit import authority

    monkeypatch.setenv(authority.KEY_PASSPHRASE_ENV, "e2e passphrase")
    pem = key_dir / "ci.pem"
    pub = authority.generate_encrypted_key(pem)
    authority.register_principal(
        key_dir, role="admitter_key", principal_id="ci:e2e", public_key_hex=pub
    )
    return authority.principal_from_key(authority.load_encrypted_key(pem), key_dir)


def _assert_bundle_names_its_surface(bundle_dir: Path) -> None:
    import argparse
    import json
    from types import SimpleNamespace

    from openadapt_flow.__main__ import _surface_selection_gate

    workflow = json.loads((bundle_dir / "workflow.json").read_text(encoding="utf-8"))
    assert workflow["surface"] == "web"
    assert workflow["execution_mode"] == "in_session"
    cfg = SimpleNamespace(backend=SimpleNamespace(model_fields_set=set()))
    bound = SimpleNamespace(surface=workflow["surface"], backend_hints=None)
    args = argparse.Namespace(_execution_profile="standard", backend=None)
    assert _surface_selection_gate(args, cfg, bound, operation="run") is None
    # Control: the same Standard run of a bundle without a surface is refused.
    unbound = SimpleNamespace(surface=None, backend_hints=None)
    args = argparse.Namespace(_execution_profile="standard", backend=None)
    assert _surface_selection_gate(args, cfg, unbound, operation="run") == 2


def test_anthropic_trajectory_miss_admit_hit_and_halt(
    mockmed: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = RecordedTrajectoryAgent.from_file(FIXTURES / "anthropic_add_note.json")
    jit = _jit(mockmed, agent, tmp_path / "cache")

    # Cache miss: the agent explores once; the result is a candidate.
    miss = jit.run(note=DEMO_NOTE)
    assert miss.status == "needs_human_admit", miss.detail
    assert miss.cache == "miss" and miss.agent_called and agent.calls == 1
    assert not jit.admitted
    candidate = miss.candidate
    assert candidate is not None
    assert candidate["distilled"]["dropped"] == []
    assert (
        candidate["distilled"]["steps_in"] == candidate["distilled"]["steps_out"] == 8
    )
    [proposal] = candidate["cleanup"]
    assert proposal["steps"] == ["step_003"]
    assert [p["name"] for p in candidate["params"]["lifted"]] == ["note"]
    assert candidate["effects"] and not any(
        e["needs_operator_confirmation"] for e in candidate["effects"]
    )

    # The candidate does not admit itself, and the agent is not run again.
    pending = jit.run(note=DEMO_NOTE)
    assert pending.status == "needs_human_admit" and pending.cache == "pending"
    assert agent.calls == 1 and not jit.admitted

    ci = _ci_key(tmp_path / "admission-keys", monkeypatch)
    with pytest.raises(AdmissionError, match="confirm the parameters"):
        jit.admit_with_key(ci)
    with pytest.raises(AdmissionError, match="not a human principal"):
        jit.confirm_params(
            principal_id="agent:anthropic", accept_params=["note"], confirm="ok"
        )
    with pytest.raises(AdmissionError, match="confirm the parameters"):
        jit.review(principal_id="e2e-reviewer", reviewed_steps=[], confirm="ok")
    # Confirming the parameter recompiles the program, and returns the steps
    # of the result. Those are the steps the review asks for, first time.
    with pytest.raises(AdmissionError, match="explicit human confirmation"):
        jit.confirm_params(
            principal_id="e2e-reviewer", accept_params=["note"], approve_detour=proposal
        )
    with pytest.raises(AdmissionError, match="unchanged proposed detour"):
        jit.confirm_params(
            principal_id="e2e-reviewer",
            accept_params=["note"],
            approve_detour={**proposal, "steps": ["step_002", "step_003"]},
            confirm=True,
        )
    with pytest.raises(AdmissionError, match="unchanged proposed detour"):
        jit.confirm_params(
            principal_id="e2e-reviewer",
            accept_params=["note"],
            approve_detour={**proposal, "recording_sha256": "a" * 64},
            confirm=True,
        )
    confirmed = jit.confirm_params(
        principal_id="e2e-reviewer",
        accept_params=["note"],
        approve_detour=proposal,
        confirm=True,
    )
    assert confirmed["steps"] == [f"step_{i:03}" for i in range(8) if i != 3]
    review = jit.candidate()["cleanup_review"]
    assert review["principal_id"] == "e2e-reviewer"
    assert review["removed"] == ["step_003"] and review["before"] != confirmed["digest"]
    assert confirmed["steps"] == [s["id"] for s in jit.status()["steps"]]
    jit.review(
        principal_id="e2e-reviewer", reviewed_steps=confirmed["steps"], confirm="ok"
    )
    with pytest.raises(AdmissionError, match="already reviewed"):
        jit.confirm_params(
            principal_id="e2e-reviewer", accept_params=["note"], confirm="ok"
        )
    with pytest.raises(AdmissionError, match="no passing canary"):
        jit.admit_with_key(ci)

    canary = jit.canary(principal_id="e2e-operator", note="Canary test note")
    assert canary.status == "VERIFIED", canary.halt_reason or canary.detail
    assert canary.model_calls == 0 and not canary.agent_called and agent.calls == 1
    # No terminal here, so a name alone can't admit; the registered key can.
    with pytest.raises(AdmissionError, match="interactive terminal"):
        jit.admit(principal_id="e2e-reviewer", confirm="ok")
    record = jit.admit_with_key(ci)["manifest"]
    assert record["state"] == "ADMITTED" and len(record["digest"]) == 64
    assert record["admitted_by_principal_id"] == "ci:e2e"
    assert record["admission_mode"] == "admitter_key"
    assert record["reviewed_by_principal_id"] == "e2e-reviewer"
    assert record["readback"] and all(row["ok"] for row in record["readback"])
    assert {e["evidence"] for row in record["readback"] for e in row["effects"]} == {
        "independent_readback"
    }
    # A hosted Standard `run` passes no --backend, so the admitted bundle must
    # name its execution surface itself, or the surface gate refuses it.
    _assert_bundle_names_its_surface(jit.bundle_dir)

    # Cache hit with a new value: the governed program, no model calls, VERIFIED.
    hit = jit.run(note=NEW_NOTE)
    assert hit.status == "VERIFIED", hit.halt_reason or hit.detail
    assert hit.cache == "hit" and not hit.agent_called and hit.model_calls == 0
    assert agent.calls == 1
    rows = _records(mockmed)
    assert [r["note"] for r in rows] == [NEW_NOTE]
    tiers = {
        evidence.verification_tier
        for step in hit.report.results
        for evidence in step.effect_evidence
        if evidence.final_verdict == "confirmed"
    }
    assert tiers and all(t is not None for t in tiers)

    # A halt goes to the inbox and back to the caller. The agent is not called.
    halts: list[JitResult] = []
    broken = _jit(
        mockmed, agent, tmp_path / "cache", fault="optimistic", on_halt=halts.append
    )
    halted = broken.run(note=NEW_NOTE)
    assert halted.status == "HALTED"
    assert not halted.agent_called and agent.calls == 1
    assert halted.model_calls == 0
    assert halted.inbox_item is not None and halted.inbox_item.is_file()
    assert halts == [halted]
    assert _records(mockmed) == []  # the screen said saved; the record says no


@pytest.mark.parametrize("fixture", ["openai_add_note", "playwright_mcp_add_note"])
def test_other_dialects_produce_a_candidate(
    mockmed: str, tmp_path: Path, fixture: str
) -> None:
    agent = RecordedTrajectoryAgent.from_file(FIXTURES / f"{fixture}.json")
    jit = _jit(mockmed, agent, tmp_path / "cache")
    miss = jit.run(note=DEMO_NOTE)
    assert miss.status == "needs_human_admit", miss.detail
    assert miss.candidate is not None
    assert [p["name"] for p in miss.candidate["params"]["lifted"]] == ["note"]
    assert {e["kind"] for e in miss.candidate["effects"]} >= {"record_written"}
    assert not jit.admitted


def test_snapshot_refs_produce_no_candidate(mockmed: str, tmp_path: Path) -> None:
    agent = RecordedTrajectoryAgent.from_file(
        FIXTURES / "playwright_mcp_snapshot_refs.json"
    )
    jit = _jit(mockmed, agent, tmp_path / "cache")
    result = jit.run(note=DEMO_NOTE)
    assert result.status == "unsupported"
    assert "snapshot ref" in (result.detail or "")
    assert jit.candidate() is None and not jit.admitted
    assert list(jit.task_dir.glob("refused-*"))


def test_pend_only_on_the_verified_canary_copy(mockmed, tmp_path, monkeypatch):
    from dataclasses import replace

    from openadapt_flow.runtime.test_copy import TestCopyApprovalGate

    agent = RecordedTrajectoryAgent.from_file(FIXTURES / "playwright_mcp_add_note.json")
    jit = _jit(mockmed, agent, tmp_path / "cache")

    def reset():
        _http_json(f"{mockmed}/api/reset", method="POST", body={})
        assert _records(mockmed) == []

    jit.app = replace(
        jit.app, reset=reset, setup=lambda page: page.evaluate("LABEL_SAVE = 'Pend'")
    )
    assert jit.run(note=DEMO_NOTE).status == "needs_human_admit"
    confirmed = jit.confirm_params(
        principal_id="e2e-reviewer", accept_params=["note"], confirm=True
    )
    jit.review(
        principal_id="e2e-reviewer", reviewed_steps=confirmed["steps"], confirm=True
    )
    # A reset callback and a loopback address alone confer no approval.
    blocked = jit.canary(principal_id="e2e-operator", note=NEW_NOTE)
    assert blocked.status == "HALTED", blocked.detail
    assert "per-save approval" in blocked.report.results[-1].error
    assert _records(mockmed) == []

    checked = []

    def isolated(backend):
        checked.append(backend)
        return backend.page.evaluate("location.origin") == mockmed

    jit.test_copy_approval = TestCopyApprovalGate(
        is_live_environment=lambda: False, verify_isolated_copy=isolated
    )
    canary = jit.canary(principal_id="e2e-operator", note=NEW_NOTE)
    assert canary.status == "VERIFIED", canary.halt_reason or canary.detail
    assert len(checked) >= 2 and checked[0] is checked[-1]
    assert [r["note"] for r in _records(mockmed)] == [NEW_NOTE]
    jit.admit_with_key(_ci_key(tmp_path / "admission-keys", monkeypatch))
    # An ordinary cache hit can never reuse the canary's approval.
    hit = jit.run(note=NEW_NOTE)
    assert (
        hit.status == "HALTED" and "per-save approval" in hit.report.results[-1].error
    )
    assert _records(mockmed) == []
