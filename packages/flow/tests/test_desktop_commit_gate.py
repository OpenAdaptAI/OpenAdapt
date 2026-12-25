"""The desktop commit gate: window allowlist, held submit, single-use signed approval."""

from __future__ import annotations

import base64
import dataclasses
from pathlib import Path
from typing import Any, Optional

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openadapt_flow.agent_guard.desktop_commit_gate import (
    REFUSAL_CODES,
    ApprovalToken,
    CommitGateRefused,
    CommitPacket,
    DesktopCommitGate,
    WindowAllowlist,
    WindowRule,
    WindowTarget,
    allowlist_from_config,
    approver_key_id,
    attachment_digest,
    sign_approval_token,
)
from openadapt_flow.single_use import SingleUseLedger

APPROVER = Ed25519PrivateKey.from_private_bytes(bytes([3]) * 32)
STRANGER = Ed25519PrivateKey.from_private_bytes(bytes([4]) * 32)
FORM = WindowTarget(process="records.exe", title="Record 17 - Edit", pid=410)
OTHER = WindowTarget(process="mail.exe", title="Inbox", pid=77)
ALLOW = WindowAllowlist.of(WindowRule("records.exe", r"Record \d+ - Edit"))


class World:
    """A stand-in desktop: one foreground window, one form, files on disk."""

    def __init__(self) -> None:
        self.foreground: Optional[WindowTarget] = FORM
        self.fields = {"Plan": "Standard", "Start date": "2026-01-01", "Notes": ""}
        self.files = {"referral.pdf": b"%PDF referral v1"}
        self.submitted: list[CommitPacket] = []
        self.now = 1_800_000_000.0

    def packet(self) -> CommitPacket:
        return CommitPacket(
            action="submit",
            target=FORM,
            fields=dict(self.fields),
            attachments={n: attachment_digest(b) for n, b in self.files.items()},
        )

    def submit(self, packet: CommitPacket) -> str:
        self.submitted.append(packet)
        return "submitted"

    def gate(self, **options: Any) -> DesktopCommitGate:
        settings: dict[str, Any] = {
            "allowlist": ALLOW,
            "foreground": lambda: self.foreground,
            "trusted_approver_keys": [APPROVER.public_key().public_bytes_raw()],
            "clock": lambda: self.now,
        }
        settings.update(options)
        return DesktopCommitGate(**settings)


def _approve(world: World, hold: Any, key: Ed25519PrivateKey = APPROVER, **kw: Any):
    return sign_approval_token(key, hold, now=world.now, **kw)


def _release(world: World, gate: DesktopCommitGate, hold: Any, token: Any) -> Any:
    return gate.dispatch(
        hold.hold_id, token, read_packet=world.packet, dispatch=world.submit
    )


def _refused(world: World, gate: DesktopCommitGate, hold: Any, token: Any) -> str:
    with pytest.raises(CommitGateRefused) as caught:
        _release(world, gate, hold, token)
    assert caught.value.code in REFUSAL_CODES
    return caught.value.code


# -- window and process allowlist ---------------------------------------------


def test_allowed_foreground_window_passes_and_others_are_refused() -> None:
    world = World()
    gate = world.gate()
    assert gate.guard_action(FORM, lambda: "clicked") == "clicked"

    for target, code in [
        (OTHER, "window_not_allowed"),
        (WindowTarget("records.exe", "Settings"), "window_not_allowed"),
        (WindowTarget("records.exe", "Record 17 - Edit - extra"), "window_not_allowed"),
        (WindowTarget("", "Record 17 - Edit"), "window_unknown"),
        (None, "window_unknown"),
    ]:
        ran: list[int] = []
        with pytest.raises(CommitGateRefused) as caught:
            gate.guard_action(target, lambda: ran.append(1))
        assert caught.value.code == code
        assert ran == []


def test_action_is_refused_when_another_window_has_focus() -> None:
    world = World()
    gate = world.gate()
    # A background window popped up: input aimed at the form would land there.
    world.foreground = OTHER
    with pytest.raises(CommitGateRefused) as caught:
        gate.guard_action(FORM, lambda: "clicked")
    assert caught.value.code == "window_not_allowed"
    # Another allowed record is in front, not the one the action names.
    world.foreground = WindowTarget("records.exe", "Record 18 - Edit", pid=410)
    with pytest.raises(CommitGateRefused) as caught:
        gate.guard_action(FORM, lambda: "clicked")
    assert caught.value.code == "window_not_foreground"
    # Same title, different process id.
    world.foreground = dataclasses.replace(FORM, pid=999)
    with pytest.raises(CommitGateRefused) as caught:
        gate.guard_action(FORM, lambda: "clicked")
    assert caught.value.code == "window_not_foreground"


def test_unknown_foreground_and_empty_allowlist_fail_closed() -> None:
    world = World()
    world.foreground = None
    with pytest.raises(CommitGateRefused) as caught:
        world.gate().guard_action(FORM, lambda: "x")
    assert caught.value.code == "window_unknown"

    def broken() -> WindowTarget:
        raise OSError("no window server")

    with pytest.raises(CommitGateRefused) as caught:
        World().gate(foreground=broken).guard_action(FORM, lambda: "x")
    assert caught.value.code == "window_unknown"

    with pytest.raises(CommitGateRefused) as caught:
        World().gate(allowlist=WindowAllowlist()).guard_action(FORM, lambda: "x")
    assert caught.value.code == "window_not_allowed"


def test_allowlist_is_data_and_matches_process_case_insensitively() -> None:
    allow = allowlist_from_config(
        [{"process": "Records.EXE"}, {"process": "viewer", "title_pattern": "Doc .*"}]
    )
    assert allow.permits(WindowTarget("records.exe", "anything"))
    assert allow.permits(WindowTarget("viewer", "Doc 4"))
    assert not allow.permits(WindowTarget("viewer", "Other"))
    assert not allow.permits(WindowTarget("records.exe.evil", "anything"))
    with pytest.raises(ValueError):
        allowlist_from_config([{"process": ""}])
    with pytest.raises(Exception):
        allowlist_from_config([{"process": "a", "title_pattern": "("}])


# -- held submit and signed approval ------------------------------------------


def test_approved_packet_is_dispatched_exactly_once() -> None:
    world = World()
    gate = world.gate()
    hold = gate.hold(world.packet())
    assert gate.status(hold.hold_id) == "held"
    assert world.submitted == []

    token = _approve(world, hold)
    assert _release(world, gate, hold, token) == "submitted"
    assert world.submitted == [world.packet()]
    assert gate.status(hold.hold_id) == "dispatched"

    evidence = gate.evidence(hold.hold_id)
    assert evidence["state"] == "dispatched"
    assert evidence["packet_digest"] == world.packet().digest()
    assert evidence["field_count"] == 3 and evidence["attachment_count"] == 1


def test_submit_without_a_token_is_held() -> None:
    world = World()
    gate = world.gate()
    hold = gate.hold(world.packet())
    assert _refused(world, gate, hold, None) == "token_missing"
    assert world.submitted == []
    # The hold is still there for a real approval.
    assert _release(world, gate, hold, _approve(world, hold)) == "submitted"


def test_hold_is_refused_outside_the_allowlist() -> None:
    world = World()
    gate = world.gate()
    world.foreground = OTHER
    with pytest.raises(CommitGateRefused):
        gate.hold(world.packet())
    packet = dataclasses.replace(World().packet(), target=OTHER)
    with pytest.raises(CommitGateRefused):
        World().gate().hold(packet)


def test_replayed_token_is_refused_and_never_dispatches_again() -> None:
    world = World()
    gate = world.gate()
    hold = gate.hold(world.packet())
    token = _approve(world, hold)
    _release(world, gate, hold, token)
    assert _refused(world, gate, hold, token) == "hold_already_dispatched"
    assert _refused(world, gate, hold, token) == "hold_already_dispatched"
    assert len(world.submitted) == 1


def test_token_used_elsewhere_is_a_replay_and_cancels_the_hold(tmp_path: Path) -> None:
    # Two gate processes share one ledger. A token already spent in one is a
    # replay in the other, and the waiting hold is cancelled.
    world = World()
    first = world.gate(token_ledger=SingleUseLedger(tmp_path / "tokens"))
    hold = first.hold(world.packet())
    token = _approve(world, hold)

    second = world.gate(token_ledger=SingleUseLedger(tmp_path / "tokens"))
    second._holds[hold.hold_id] = dataclasses.replace(first._holds[hold.hold_id])
    assert _release(world, first, hold, token) == "submitted"

    assert _refused(world, second, hold, token) == "token_replayed"
    assert second.status(hold.hold_id) == "invalidated"
    # A fresh token can't revive a cancelled hold.
    assert _refused(world, second, hold, _approve(world, hold)) == "hold_invalidated"
    assert len(world.submitted) == 1


def test_token_for_one_hold_does_not_release_another() -> None:
    world = World()
    gate = world.gate()
    first = gate.hold(world.packet())
    second = gate.hold(world.packet())
    assert first.packet_digest == second.packet_digest
    assert first.hold_id != second.hold_id
    assert _refused(world, gate, second, _approve(world, first)) == "token_wrong_hold"
    assert world.submitted == []


# -- the approval is bound to the exact packet --------------------------------


@pytest.mark.parametrize(
    "change",
    [
        lambda w: w.fields.__setitem__("Plan", "Premium"),
        lambda w: w.fields.__setitem__("Notes", " "),
        lambda w: w.fields.__setitem__("Start date", "2026-01-02"),
        lambda w: w.fields.__setitem__("New field", "x"),
        lambda w: w.fields.pop("Notes"),
        lambda w: w.files.__setitem__("referral.pdf", b"%PDF referral v2"),
        lambda w: w.files.__setitem__("extra.pdf", b"another file"),
        lambda w: w.files.pop("referral.pdf"),
    ],
)
def test_any_field_or_attachment_change_cancels_the_approval(change) -> None:
    world = World()
    gate = world.gate()
    hold = gate.hold(world.packet())
    token = _approve(world, hold)
    original_fields, original_files = dict(world.fields), dict(world.files)

    change(world)
    assert _refused(world, gate, hold, token) == "packet_changed"
    assert world.submitted == []
    assert gate.status(hold.hold_id) == "invalidated"
    assert gate.evidence(hold.hold_id)["reason"] == "packet_changed"

    # Putting the value back does not bring the approval back.
    world.fields, world.files = original_fields, original_files
    assert _refused(world, gate, hold, token) == "hold_invalidated"
    assert world.submitted == []

    # A new hold with a new approval is the only way forward.
    fresh = gate.hold(world.packet())
    assert _refused(world, gate, fresh, token) == "token_wrong_hold"
    assert _release(world, gate, fresh, _approve(world, fresh)) == "submitted"


def test_change_noticed_while_waiting_cancels_before_any_token_arrives() -> None:
    world = World()
    gate = world.gate()
    hold = gate.hold(world.packet())
    assert gate.recheck(hold.hold_id, world.packet) is True
    world.fields["Plan"] = "Premium"
    assert gate.recheck(hold.hold_id, world.packet) is False
    world.fields["Plan"] = "Standard"
    assert _refused(world, gate, hold, _approve(world, hold)) == "hold_invalidated"


def test_token_signed_for_other_content_is_refused() -> None:
    world = World()
    gate = world.gate()
    hold = gate.hold(world.packet())
    # The approver signed a different packet under this hold id.
    other = dataclasses.replace(hold, packet_digest="sha256:" + "0" * 64)
    assert _refused(world, gate, hold, _approve(world, other)) == "token_wrong_packet"
    # Editing the token's digest after signing breaks the signature.
    token = _approve(world, other)
    forged = dataclasses.replace(token, packet_digest=hold.packet_digest)
    assert _refused(world, gate, hold, forged) == "token_bad_signature"
    assert world.submitted == []


def test_unreadable_packet_at_dispatch_cancels_the_hold() -> None:
    world = World()
    gate = world.gate()
    hold = gate.hold(world.packet())

    def unreadable() -> CommitPacket:
        raise OSError("attachment missing")

    with pytest.raises(CommitGateRefused) as caught:
        gate.dispatch(
            hold.hold_id,
            _approve(world, hold),
            read_packet=unreadable,
            dispatch=world.submit,
        )
    assert caught.value.code == "packet_unreadable"
    assert gate.status(hold.hold_id) == "invalidated"
    assert world.submitted == []


# -- who may approve, and for how long ---------------------------------------


def test_untrusted_or_malformed_tokens_are_refused() -> None:
    world = World()
    gate = world.gate()
    hold = gate.hold(world.packet())
    assert _refused(world, gate, hold, _approve(world, hold, STRANGER)) == (
        "token_untrusted_key"
    )
    # A stranger's signature under the trusted key's id.
    stolen_id = dataclasses.replace(
        _approve(world, hold, STRANGER),
        key_id=approver_key_id(APPROVER.public_key().public_bytes_raw()),
    )
    assert _refused(world, gate, hold, stolen_id) == "token_bad_signature"
    good = _approve(world, hold)
    for bad in (
        dataclasses.replace(good, signature="!!!"),
        dataclasses.replace(good, signature=base64.b64encode(b"x").decode()),
        dataclasses.replace(good, schema="other/v1"),
        "not a token",
    ):
        assert _refused(world, gate, hold, bad) == "token_malformed"
    assert _refused(world, World().gate(trusted_approver_keys=None), hold, good) == (
        "hold_unknown"
    )
    no_keys = world.gate(trusted_approver_keys=[])
    held = no_keys.hold(world.packet())
    assert _refused(world, no_keys, held, _approve(world, held)) == (
        "token_untrusted_key"
    )
    assert world.submitted == []
    with pytest.raises(ValueError):
        world.gate(trusted_approver_keys={"approver-ed25519-wrong": bytes(32)})


def test_expired_and_future_tokens_and_expired_holds_are_refused() -> None:
    world = World()
    gate = world.gate(hold_ttl_s=600)
    hold = gate.hold(world.packet())
    token = _approve(world, hold, ttl_s=60)

    world.now += 61
    assert _refused(world, gate, hold, token) == "token_expired"
    future = sign_approval_token(APPROVER, hold, now=world.now + 3600)
    assert _refused(world, gate, hold, future) == "token_not_yet_valid"
    overlong = _approve(world, hold, ttl_s=7 * 24 * 3600)
    assert _refused(world, gate, hold, overlong) == "token_malformed"

    world.now += 600
    assert _refused(world, gate, hold, _approve(world, hold)) == "hold_expired"
    assert gate.status(hold.hold_id) == "invalidated"
    assert world.submitted == []


def test_dispatch_is_refused_when_focus_moved_after_approval() -> None:
    world = World()
    gate = world.gate()
    hold = gate.hold(world.packet())
    token = _approve(world, hold)
    world.foreground = OTHER
    assert _refused(world, gate, hold, token) == "window_not_allowed"
    assert world.submitted == []
    # Focus came back and nothing changed: the same approval still applies.
    world.foreground = FORM
    assert _release(world, gate, hold, token) == "submitted"


def test_failed_submit_is_not_retried_by_the_gate() -> None:
    world = World()
    gate = world.gate()
    hold = gate.hold(world.packet())
    token = _approve(world, hold)

    def crash(_packet: CommitPacket) -> str:
        raise RuntimeError("input dispatcher died mid-submit")

    with pytest.raises(RuntimeError):
        gate.dispatch(hold.hold_id, token, read_packet=world.packet, dispatch=crash)
    # The outcome is unknown, so the same approval can't submit again.
    assert _refused(world, gate, hold, token) == "hold_already_dispatched"
    assert world.submitted == []


def test_log_and_refusals_hold_no_field_values_titles_or_file_names() -> None:
    world = World()
    world.fields["Plan"] = "VERY-PRIVATE-VALUE"
    gate = world.gate()
    hold = gate.hold(world.packet())
    world.fields["Plan"] = "ANOTHER-PRIVATE-VALUE"
    with pytest.raises(CommitGateRefused) as caught:
        _release(world, gate, hold, _approve(world, hold))
    text = repr(gate.events) + repr(gate.evidence(hold.hold_id)) + str(caught.value)
    text += repr(hold)
    for secret in ("PRIVATE", "Record 17", "referral.pdf", "Start date"):
        assert secret not in text


def test_packet_digest_is_order_independent_and_content_exact() -> None:
    a = CommitPacket("submit", FORM, {"x": "1", "y": "2"}, {})
    b = CommitPacket("submit", FORM, {"y": "2", "x": "1"}, {})
    assert a.digest() == b.digest()
    assert a.digest() != CommitPacket("save_draft", FORM, {"x": "1", "y": "2"}).digest()
    assert a.digest() != CommitPacket("submit", FORM, {"x": "1", "y": "2 "}).digest()
    assert a.digest() != dataclasses.replace(a, target=OTHER).digest()
    with pytest.raises(ValueError):
        CommitPacket("submit", FORM, {}, {"f.pdf": "not-a-digest"})
    with pytest.raises(TypeError):
        CommitPacket("submit", FORM, {"x": 1}, {})  # type: ignore[dict-item]
    assert isinstance(
        _approve(World(), World().gate().hold(World().packet())), ApprovalToken
    )
