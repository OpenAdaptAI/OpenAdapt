"""Tests for opt-in Decision Book retention and measured timing in TicketWorkbenchService."""

from __future__ import annotations

import json
from pathlib import Path

from openadapt_desktop.ticket_workbench import TicketWorkbenchService


def test_decision_book_retention_is_opt_in_and_tracks_measured_timing(
    tmp_path: Path,
) -> None:
    svc = TicketWorkbenchService(tmp_path)
    created = svc.create_client(client_id="acme-msp", display_name="Acme MSP")
    assert created["ok"] is True

    # Default call: privacy-by-default -> NO decision_book.jsonl created, estimated basis
    r1 = svc.record_approval_and_learn(
        client_id="acme-msp",
        draft_id="draft-1",
        decision="approved",
        original_reply="Long initial draft reply.",
        final_reply="Short reply.",
    )
    assert r1["ok"] is True
    assert r1["decision_example_id"] is None
    assert r1["time_saved_basis"] == "estimated"
    book_path = tmp_path / "clients" / "acme-msp" / "decision_book.jsonl"
    assert not book_path.exists()

    # Opt-in retention + measured handling seconds + blind_entry flag
    r2 = svc.record_approval_and_learn(
        client_id="acme-msp",
        draft_id="draft-2",
        decision="approved",
        original_reply="Draft: reset VPN gateway.",
        final_reply="Final: flush DNS then switch to secondary IKEv2 gateway.",
        measured_handling_seconds=42.5,
        retain_decision_examples=True,
        retention_days=14,
        blind_entry=True,
        input_text="Ticket #202: VPN error 809 on home router",
        provider_revision={"model": "llama3.2:3b", "prompt_digest": "a" * 64},
    )
    assert r2["ok"] is True
    assert r2["decision_example_id"] is not None
    assert r2["time_saved_basis"] == "measured"
    assert r2["stats"]["measured_reviews"] == 1
    assert r2["stats"]["measured_handling_seconds_total"] == 42.5
    assert r2["stats"]["decision_examples_retained"] == 1

    assert book_path.is_file()
    lines = [
        json.loads(ln) for ln in book_path.read_text(encoding="utf-8").splitlines() if ln.strip()
    ]
    assert len(lines) == 1
    rec = lines[0]
    assert rec["schema_version"] == "openadapt.decision-example/v1"
    assert rec["client_id"] == "acme-msp"
    assert rec["blind_entry"] is True
    assert rec["proposed_output"] == "Draft: reset VPN gateway."
    assert rec["reviewed_output"] == "Final: flush DNS then switch to secondary IKEv2 gateway."
    assert rec["provider_revision"]["model"] == "llama3.2:3b"
    assert len(rec["input_digest"]) == 64

    # Cross-client isolation: another client has no access to acme-msp's book
    svc.create_client(client_id="beta-msp", display_name="Beta MSP")
    assert not (tmp_path / "clients" / "beta-msp" / "decision_book.jsonl").exists()
