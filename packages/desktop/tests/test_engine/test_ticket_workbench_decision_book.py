"""Tests for opt-in Decision Book retention, retention caps, pruning, and IPC consent."""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openadapt_desktop import triage_service
from openadapt_desktop.ticket_workbench import (
    TicketWorkbenchService,
    ticket_workbench_handlers,
)


@pytest.fixture(autouse=True)
def no_real_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests must not depend on a model running on this computer."""

    def refused(*_args: object, **_kwargs: object) -> None:
        raise ConnectionRefusedError

    monkeypatch.setattr(triage_service, "_default_chat_transport", refused)


def _draft(svc: TicketWorkbenchService, client_id: str) -> dict:
    """A real saved draft. Approval accepts nothing else."""
    draft = svc.analyze_and_draft(client_id=client_id, ticket_text="VPN timeout error 809")
    assert draft["ok"] is True, draft
    return draft


def test_decision_book_retention_is_opt_in_and_tracks_measured_timing(
    tmp_path: Path,
) -> None:
    svc = TicketWorkbenchService(tmp_path)
    created = svc.create_client(client_id="acme-msp", display_name="Acme MSP", retention_days=14)
    assert created["ok"] is True

    # Default call: privacy-by-default -> NO decision_book.jsonl created, no time claimed
    r1 = svc.record_approval_and_learn(
        client_id="acme-msp",
        draft_id=_draft(svc, "acme-msp")["draft_id"],
        decision="approved",
        final_reply="Short reply.",
    )
    assert r1["ok"] is True
    assert r1["decision_example_id"] is None
    assert r1["time_saved_basis"] == "none"
    book_path = tmp_path / "clients" / "acme-msp" / "decision_book.jsonl"
    assert not book_path.exists()

    # Opt-in retention + measured handling seconds + blind_entry flag
    r2 = svc.record_approval_and_learn(
        client_id="acme-msp",
        draft_id=_draft(svc, "acme-msp")["draft_id"],
        decision="approved",
        final_reply="Final: flush DNS then switch to secondary IKEv2 gateway.",
        measured_handling_seconds=42.5,
        retain_decision_examples=True,
        retention_days=7,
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
    if os.name != "nt":
        assert stat.S_IMODE(book_path.stat().st_mode) == 0o600
    lines = [
        json.loads(ln) for ln in book_path.read_text(encoding="utf-8").splitlines() if ln.strip()
    ]
    assert len(lines) == 1
    rec = lines[0]
    assert rec["schema_version"] == "openadapt.decision-example/v1"
    assert rec["client_id"] == "acme-msp"
    assert rec["blind_entry"] is True
    # The draft on disk, not text the caller sent.
    assert "We received your request" in rec["proposed_output"]
    assert rec["reviewed_output"] == "Final: flush DNS then switch to secondary IKEv2 gateway."
    assert rec["provider_revision"]["model"] == "llama3.2:3b"
    assert len(rec["input_digest"]) == 64

    # Cross-client isolation: another client has no access to acme-msp's book
    svc.create_client(client_id="beta-msp", display_name="Beta MSP")
    assert not (tmp_path / "clients" / "beta-msp" / "decision_book.jsonl").exists()


def test_ipc_rejects_string_false_and_non_boolean_consent(tmp_path: Path) -> None:
    """P1-1: String 'false' must NEVER coerce to True via bool()."""
    dispatcher = SimpleNamespace(config=SimpleNamespace(data_dir=tmp_path))
    handlers = ticket_workbench_handlers(dispatcher)
    handlers["create_msp_client"](client_id="strict-msp", retention_days=1)
    svc = TicketWorkbenchService(tmp_path)

    res_str_false = handlers["approve_ticket_draft"](
        client_id="strict-msp",
        draft_id=_draft(svc, "strict-msp")["draft_id"],
        decision="approved",
        final_reply="final",
        retain_decision_examples="false",
        input_text="sensitive ticket",
    )
    assert res_str_false["ok"] is False
    assert "boolean" in res_str_false["error"].lower()
    assert not (tmp_path / "clients" / "strict-msp" / "decision_book.jsonl").exists()

    # Service boundary also rejects non-bool values
    res_direct = svc.record_approval_and_learn(
        client_id="strict-msp",
        draft_id=_draft(svc, "strict-msp")["draft_id"],
        decision="approved",
        final_reply="final",
        retain_decision_examples="false",  # type: ignore[arg-type]
    )
    assert res_direct["ok"] is False
    assert not (tmp_path / "clients" / "strict-msp" / "decision_book.jsonl").exists()


def test_retention_cap_and_independent_expiry_purge_and_symlink_refusal(
    tmp_path: Path,
) -> None:
    """P1-2: Cap retention at workspace policy, purge expired entries, refuse symlinks."""
    svc = TicketWorkbenchService(tmp_path)
    svc.create_client(client_id="one-day-msp", retention_days=1)

    before = time.time()
    r = svc.record_approval_and_learn(
        client_id="one-day-msp",
        draft_id=_draft(svc, "one-day-msp")["draft_id"],
        decision="approved",
        final_reply="final",
        retain_decision_examples=True,
        retention_days=90,  # exceeds workspace policy of 1 day
        input_text="ticket body",
    )
    assert r["ok"] is True

    book_path = tmp_path / "clients" / "one-day-msp" / "decision_book.jsonl"
    rec = json.loads(book_path.read_text(encoding="utf-8").strip())
    # Expiry must be capped to 1 day (<= before + 86400 + small clock slack)
    assert rec["expires_at"] <= before + 86400.0 + 10.0

    # Backdate expiry and verify expired record is purged on non-opted-in read/write
    rec["expires_at"] = time.time() - 10.0
    book_path.write_text(json.dumps(rec) + "\n", encoding="utf-8")

    listed = svc.list_decision_examples(client_id="one-day-msp")
    assert listed["ok"] is True
    assert listed["examples"] == []
    assert listed["pruned_expired"] == 1
    assert not book_path.exists()

    # Also verify non-opted-in approval purges expired records
    book_path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    r_no_opt = svc.record_approval_and_learn(
        client_id="one-day-msp",
        draft_id=_draft(svc, "one-day-msp")["draft_id"],
        decision="approved",
        final_reply="final",
        retain_decision_examples=False,
    )
    assert r_no_opt["ok"] is True
    assert not book_path.exists()
    assert r_no_opt["stats"]["decision_examples_retained"] == 0

    # Shortening workspace policy from 30 days to 1 day immediately purges day-2 records
    svc.create_client(client_id="shrink-msp", retention_days=30)
    r_30 = svc.record_approval_and_learn(
        client_id="shrink-msp",
        draft_id=_draft(svc, "shrink-msp")["draft_id"],
        decision="approved",
        final_reply="final",
        retain_decision_examples=True,
        input_text="ticket body",
    )
    assert r_30["ok"] is True
    shrink_book = tmp_path / "clients" / "shrink-msp" / "decision_book.jsonl"
    rec_30 = json.loads(shrink_book.read_text(encoding="utf-8").strip())
    rec_30["recorded_at"] = time.time() - 2 * 86400.0
    rec_30["expires_at"] = rec_30["recorded_at"] + 30 * 86400.0
    shrink_book.write_text(json.dumps(rec_30) + "\n", encoding="utf-8")
    svc.create_client(client_id="shrink-msp", retention_days=1)
    listed_shrunk = svc.list_decision_examples(client_id="shrink-msp")
    assert listed_shrunk["ok"] is True
    assert listed_shrunk["examples"] == []
    assert listed_shrunk["pruned_expired"] == 1
    assert not shrink_book.exists()

    # Corrupted workspace.json must refuse retention instead of defaulting to 30 days
    meta_path = tmp_path / "clients" / "shrink-msp" / "workspace.json"
    meta_path.write_text("{corrupt-json", encoding="utf-8")
    r_corrupt = svc.record_approval_and_learn(
        client_id="shrink-msp",
        draft_id=_draft(svc, "shrink-msp")["draft_id"],
        decision="approved",
        final_reply="final",
        retain_decision_examples=True,
    )
    assert r_corrupt["ok"] is False
    assert not shrink_book.exists()

    # Deleting workspace.json + calling analyze_and_draft/upsert_kb_doc must not restore 30d default
    svc.create_client(client_id="deleted-meta", retention_days=1)
    del_meta = tmp_path / "clients" / "deleted-meta" / "workspace.json"
    del_meta.unlink()
    svc.upsert_kb_doc(client_id="deleted-meta", filename="note.md", content="hello")
    svc.analyze_and_draft(client_id="deleted-meta", ticket_text="VPN timeout error 809")
    r_after_del = svc.record_approval_and_learn(
        client_id="deleted-meta",
        draft_id=_draft(svc, "deleted-meta")["draft_id"],
        decision="approved",
        final_reply="final",
        retain_decision_examples=True,
    )
    assert r_after_del["ok"] is False
    assert not (tmp_path / "clients" / "deleted-meta" / "decision_book.jsonl").exists()

    # Symlinked decision_book.jsonl inside workspace must be refused
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    book_path.symlink_to(outside)
    r_sym = svc.record_approval_and_learn(
        client_id="one-day-msp",
        draft_id=_draft(svc, "one-day-msp")["draft_id"],
        decision="approved",
        final_reply="final",
        retain_decision_examples=True,
    )
    assert r_sym["ok"] is False
    assert "symlink" in r_sym["error"].lower()
    assert outside.read_text(encoding="utf-8") == "secret\n"
