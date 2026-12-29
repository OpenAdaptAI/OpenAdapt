"""Synthetic records only. The readback adapter opens files the target saved."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Literal, cast

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import ValidationError

from openadapt_flow.cross_app_transfer import (
    AuthorityTier,
    ClickApprovalToken,
    CrossAppTransferPlan,
    CrossAppTransferReceipt,
    CrossAppTransferRunner,
    EntityIdentity,
    FilingReadback,
    SourceArtifact,
    TargetFilingSpec,
    verify_cross_app_entity_match,
    verify_receipt,
)
from openadapt_flow.verdict import FailClosed

NOW = datetime(2026, 5, 12, 10, tzinfo=UTC)
EXPORT = b"synthetic report"
DIGEST = sha256(EXPORT).hexdigest()
PATIENT = EntityIdentity(
    primary_id="00042197",
    secondary_id="1974-03-09",
    display_name="DOE, JANE",
    source_surface="desktop",
    captured_at_utc=NOW,
    banner_sha256=sha256(b"viewer").hexdigest(),
)
ACCOUNT = PATIENT.model_copy(
    update={
        "primary_id": "ACCT-940050",
        "secondary_id": "INV-22045",
        "display_name": "Example Supply",
    }
)
POLICY = PATIENT.model_copy(
    update={
        "primary_id": "POL-70031",
        "secondary_id": "CLAIM-413",
        "display_name": "Sample Freight",
        "source_surface": "browser",
    }
)


def make_plan(
    entity: EntityIdentity = PATIENT,
    source: str = "Diagnostic viewer",
    target: str = "Web EMR",
    surface: Literal["browser", "desktop", "vdi_rdp"] = "browser",
    *,
    tier: AuthorityTier = AuthorityTier.STAGE_DRAFT,
    native_draft: bool = True,
    click: bool = True,
    fields: dict[str, str] | None = None,
) -> CrossAppTransferPlan:
    return CrossAppTransferPlan(
        artifact=SourceArtifact(
            artifact_id="export-private-7",
            artifact_kind="pdf",
            content_sha256=DIGEST,
            byte_size=len(EXPORT),
            captured_at_utc=NOW,
            max_age_seconds=60,
            source_app=source,
            source_entity=entity,
            metadata={"page_count": 1},
        ),
        filing_spec=TargetFilingSpec(
            target_app=target,
            target_surface=surface,
            authority_tier=tier,
            supports_native_draft=native_draft,
            required_fields=fields or {"category": "Diagnostic report"},
            route_to="review-inbox",
            require_click_approval=click,
        ),
    )


class Target:
    def __init__(self, folder: Path, plan: CrossAppTransferPlan):
        self.folder = folder
        self.active = plan.artifact.source_entity.model_copy(
            update={
                "display_name": "Jane Doe"
                if plan.artifact.source_entity == PATIENT
                else plan.artifact.source_entity.display_name,
                "source_surface": plan.filing_spec.target_surface,
                "banner_sha256": sha256(b"target").hexdigest(),
            }
        )
        self.reads = 0
        self.switch_at: int | None = None
        self.events: list[str] = []
        self.writes: list[str] = []
        self.fields: dict[str, str] = {}
        self.route: str | None = None
        self.attachment: bytes | None = None

    def read_active_entity(self, spec: TargetFilingSpec) -> EntityIdentity:
        self.events.append("read")
        self.reads += 1
        if self.reads == self.switch_at:
            self.active = self.active.model_copy(update={"primary_id": "00042179"})
        return self.active

    def fill_form(self, plan: CrossAppTransferPlan, content: bytes) -> bool:
        self.writes.append("fill")
        self.fields = dict(plan.filing_spec.required_fields)
        self.route = plan.filing_spec.route_to
        self.attachment = content
        return True

    def _save(self, status: str) -> bool:
        self.writes.append(status)
        if self.attachment is None:
            return False
        (self.folder / "attachment").write_bytes(self.attachment)
        (self.folder / "record").write_text(self.active.model_dump_json())
        (self.folder / "status").write_text(status)
        return True

    def save_draft(self) -> bool:
        return self._save("draft")

    def commit_final(self) -> bool:
        return self._save("final")


class Case:
    def __init__(self, folder: Path, plan: CrossAppTransferPlan):
        self.plan = plan
        self.now = NOW
        self.receipts = Ed25519PrivateKey.generate()
        self.approver = Ed25519PrivateKey.generate()
        self.target = Target(folder, plan)
        self.reopened: list[tuple[EntityIdentity, str, TargetFilingSpec]] = []
        self.runner = CrossAppTransferRunner(
            target=self.target,
            receipt_key=self.receipts,
            approval_key=self.approver.public_key(),
            used_approvals=folder / "spent",
            clock=lambda: self.now,
            reopen_verifier=self.reopen,
        )

    def reopen(
        self, entity: EntityIdentity, digest: str, spec: TargetFilingSpec
    ) -> FilingReadback:
        self.reopened.append((entity, digest, spec))
        root = self.target.folder
        attachment = root / "attachment"
        return FilingReadback.model_validate(
            {
                "entity": EntityIdentity.model_validate_json(
                    (root / "record").read_text()
                ),
                "artifact_sha256": sha256(attachment.read_bytes()).hexdigest()
                if attachment.exists()
                else None,
                "status": (root / "status").read_text(),
            }
        )

    def click(self, plan: CrossAppTransferPlan) -> ClickApprovalToken:
        self.target.events.append("click")
        return ClickApprovalToken.issue(
            plan, NOW + timedelta(seconds=30), self.approver
        )

    def run(self, content: bytes | Path = EXPORT) -> CrossAppTransferReceipt:
        return self.runner.run(self.plan, content, request_approval=self.click)


@pytest.fixture
def case(tmp_path: Path) -> Case:
    return Case(tmp_path, make_plan())


def test_viewer_to_web_emr_pends_then_reopens_and_verifies_offline(case: Case) -> None:
    receipt = case.run()
    assert case.target.events == ["read", "click", "read", "read", "read"]
    assert [c.step for c in receipt.checkpoints] == [
        "pre_card",
        "pre_action",
        "pre_write",
        "pre_save",
    ]
    assert all(c.verdict.matched for c in receipt.checkpoints)
    assert case.target.writes == ["fill", "draft"]
    assert case.reopened == [(case.target.active, DIGEST, case.plan.filing_spec)]
    assert receipt.status == "staged_pending_human_sign"
    assert receipt.readback == "matched"
    assert receipt.authority_tier is AuthorityTier.STAGE_DRAFT
    assert (
        receipt.source_primary_id_sha256
        == receipt.target_primary_id_sha256
        == sha256(b"00042197").hexdigest()
    )
    assert receipt.artifact_sha256 == DIGEST
    assert verify_receipt(receipt.to_json(), case.receipts.public_key())


@pytest.mark.parametrize(
    "switch_at,step,writes",
    [
        (1, "pre_card", []),
        (2, "pre_action", []),
        (3, "pre_write", []),
        (4, "pre_save", ["fill"]),
    ],
)
def test_wrong_patient_or_chart_switch_stops_immediately(
    case: Case, switch_at: int, step: str, writes: list[str]
) -> None:
    case.target.switch_at = switch_at
    receipt = case.run()
    assert receipt.status == "blocked_entity_mismatch"
    assert len(receipt.checkpoints) == switch_at
    assert receipt.checkpoints[-1].step == step
    assert receipt.checkpoints[-1].verdict.mismatch_fields == ("primary_id",)
    assert receipt.target_primary_id_sha256 != receipt.source_primary_id_sha256
    assert case.target.writes == writes
    assert ("click" in case.target.events) == (switch_at > 1)
    assert not case.reopened
    assert receipt.verify(case.receipts.public_key())


@pytest.mark.parametrize(
    "field,value",
    [
        ("primary_id", None),
        ("primary_id", "  "),
        ("primary_id", "42197"),
        ("primary_id", "00042179"),
        ("secondary_id", None),
        ("secondary_id", "1974-03-19"),
        ("display_name", ""),
        ("display_name", " , "),
        ("display_name", "Janet Doe"),
        ("display_name", "Jane A. Doe"),
        ("display_name", "Jane Doe Jr"),
        ("display_name", "Jane Doe Doe"),
    ],
)
def test_mismatch_in_either_direction(field: str, value: str | None) -> None:
    other = PATIENT.model_copy(update={field: value})
    for left, right in [(PATIENT, other), (other, PATIENT)]:
        verdict = verify_cross_app_entity_match(left, right)
        assert not verdict.matched
        assert verdict.reason_code == "blocked_entity_mismatch"
        assert verdict.mismatch_fields == (field,)


@pytest.mark.parametrize(
    "left,right",
    [
        ("John Smith Jr", "Smith, John Sr"),
        ("John A Smith", "Smith, John B"),
        ("  ", "  "),
    ],
)
def test_names_preserve_suffixes_and_initials(left: str, right: str) -> None:
    assert not verify_cross_app_entity_match(
        PATIENT.model_copy(update={"display_name": left}),
        PATIENT.model_copy(update={"display_name": right}),
    ).matched


def test_only_secondary_can_be_omitted_on_both_sides() -> None:
    identity = PATIENT.model_copy(update={"secondary_id": None})
    other = identity.model_copy(
        update={"primary_id": " 00042197 ", "display_name": "   jane    DOE "}
    )
    assert verify_cross_app_entity_match(identity, other).matched
    for field in ("primary_id", "secondary_id"):
        missing = identity.model_copy(update={field: " "})
        assert not verify_cross_app_entity_match(missing, missing).matched


def test_legacy_desktop_emr_leaves_filled_form_for_human_signature(
    tmp_path: Path,
) -> None:
    case = Case(
        tmp_path, make_plan(target="Legacy EMR", surface="desktop", native_draft=False)
    )
    case.runner = replace(case.runner, reopen_verifier=None)
    receipt = case.run()
    assert case.target.writes == ["fill"]
    assert case.target.attachment == EXPORT
    assert case.target.fields == {"category": "Diagnostic report"}
    assert case.target.route == "review-inbox"
    assert receipt.status == "staged_pending_human_sign"
    assert receipt.readback == "not_attempted"
    assert not (tmp_path / "record").exists()


def test_carrier_portal_to_agency_management_draft_on_remote_desktop(
    tmp_path: Path,
) -> None:
    plan = make_plan(
        POLICY,
        "Carrier portal",
        "Agency management",
        "vdi_rdp",
        fields={"category": "Claim evidence"},
        click=False,
    )
    case = Case(tmp_path, plan)
    receipt = case.runner.run(plan, EXPORT)
    assert case.target.writes == ["fill", "draft"]
    assert case.target.fields == {"category": "Claim evidence"}
    assert receipt.status == "staged_pending_human_sign"
    assert receipt.readback == "matched"


@pytest.fixture
def finance(tmp_path: Path) -> Case:
    plan = make_plan(
        ACCOUNT,
        "Desktop bank statement",
        "Cloud ERP",
        fields={"invoice": "INV-22045"},
        tier=AuthorityTier.COMMIT_FINAL,
        click=False,
    )
    case = Case(tmp_path, plan)
    case.runner = replace(case.runner, policy_allow_commit_final=True)
    return case


def test_bank_to_erp_commits_with_policy_and_click(finance: Case) -> None:
    receipt = finance.run()
    assert finance.target.events[1] == "click"
    assert finance.target.writes == ["fill", "final"]
    assert finance.target.fields == {"invoice": "INV-22045"}
    assert receipt.status == "committed_final"
    assert receipt.readback == "matched"
    assert verify_receipt(receipt.to_json(), finance.receipts.public_key())


def test_policy_and_click_are_independently_required(finance: Case) -> None:
    denied = replace(finance.runner, policy_allow_commit_final=False)
    assert (
        denied.run(finance.plan, EXPORT, request_approval=finance.click).status
        == "blocked_policy"
    )
    assert finance.runner.run(finance.plan, EXPORT).status == "blocked_approval"
    assert not finance.target.writes


@pytest.mark.parametrize("name", ["case", "finance"])
@pytest.mark.parametrize(
    "problem",
    ["voice", "expired", "wrong_plan", "unknown_signer", "extended", "absent"],
)
def test_invalid_click(request: pytest.FixtureRequest, name: str, problem: str) -> None:
    scenario: Case = request.getfixturevalue(name)
    plan = scenario.plan
    token = scenario.click(plan)
    if problem == "voice":
        # A valid signature cannot turn a different method into a click.
        body = token.model_dump(mode="json", exclude={"signature"})
        body["method"] = "voice_only"
        payload = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        signature = scenario.approver.sign(
            b"openadapt.cross-app-transfer/v1/click\x00" + payload
        )
        token = token.model_copy(
            update={"method": "voice_only", "signature": signature.hex()}
        )
    elif problem == "expired":
        token = ClickApprovalToken.issue(plan, NOW, scenario.approver)
    elif problem == "wrong_plan":
        other = plan.filing_spec.model_copy(update={"route_to": "other-inbox"})
        token = scenario.click(plan.model_copy(update={"filing_spec": other}))
    elif problem == "unknown_signer":
        token = ClickApprovalToken.issue(
            plan, NOW + timedelta(minutes=1), Ed25519PrivateKey.generate()
        )
    elif problem == "extended":
        token = token.model_copy(update={"expires_at_utc": NOW + timedelta(days=1)})
    result = scenario.runner.run(
        plan, EXPORT, request_approval=lambda p: None if problem == "absent" else token
    )
    assert result.status == "blocked_approval"
    assert not scenario.target.writes


def test_two_runners_cannot_spend_same_click_even_after_restart(finance: Case) -> None:
    token = finance.click(finance.plan)

    def attempt(_: int) -> str:
        runner = replace(finance.runner)
        return runner.run(finance.plan, EXPORT, request_approval=lambda p: token).status

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == [
            "blocked_approval",
            "committed_final",
        ]
    assert attempt(3) == "blocked_approval"
    assert finance.target.writes == ["fill", "final"]


def test_read_only_checks_content_without_writing_or_requesting_click(
    tmp_path: Path,
) -> None:
    case = Case(tmp_path, make_plan(tier=AuthorityTier.READ_ONLY))
    assert case.run().status == "read_only"
    assert case.run(b"bad").status == "blocked_artifact_mismatch"
    assert case.target.events == ["read", "read"]
    assert not case.target.writes
    assert not case.reopened


@pytest.mark.parametrize("age", [-1, 61])
def test_refuses_future_and_stale_exports_before_card(case: Case, age: int) -> None:
    case.now = NOW + timedelta(seconds=age)
    assert case.run().status == "blocked_stale_artifact"
    assert not case.target.events
    assert not case.target.writes


@pytest.mark.parametrize(
    "seconds,reason", [(30, "blocked_approval"), (61, "blocked_stale_artifact")]
)
def test_expiry_during_review(case: Case, seconds: int, reason: str) -> None:
    def wait_for_review(plan: CrossAppTransferPlan) -> ClickApprovalToken:
        case.now = NOW + timedelta(seconds=seconds)
        if seconds > 60:
            return ClickApprovalToken.issue(
                plan, case.now + timedelta(seconds=30), case.approver
            )
        return case.click(plan)

    receipt = case.runner.run(case.plan, EXPORT, request_approval=wait_for_review)
    assert receipt.status == reason
    assert not case.target.writes


def test_expired_click_after_fill_cannot_commit(
    finance: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    fill = finance.target.fill_form

    def slow_fill(plan: CrossAppTransferPlan, content: bytes) -> bool:
        finance.now += timedelta(seconds=30)
        return fill(plan, content)

    monkeypatch.setattr(finance.target, "fill_form", slow_fill)
    assert finance.run().status == "blocked_approval"
    assert finance.target.writes == ["fill"]
    assert not finance.reopened


def test_file_replaced_during_approval(case: Case, tmp_path: Path) -> None:
    path = tmp_path / "export"
    path.write_bytes(EXPORT)

    def swap(plan: CrossAppTransferPlan) -> ClickApprovalToken:
        path.write_bytes(b"x" * len(EXPORT))
        return case.click(plan)

    assert (
        case.runner.run(case.plan, path, request_approval=swap).status
        == "blocked_artifact_mismatch"
    )
    assert case.run(path.read_bytes()).status == "blocked_artifact_mismatch"
    assert case.run(tmp_path / "missing").status == "blocked_artifact_mismatch"
    assert not case.target.writes


def test_size_is_checked_independently(case: Case) -> None:
    wrong = case.plan.artifact.model_copy(update={"byte_size": len(EXPORT) + 1})
    case.plan = case.plan.model_copy(update={"artifact": wrong})
    assert case.run().status == "blocked_artifact_mismatch"
    assert not case.target.writes


def test_adapter_gets_verified_snapshot_even_if_path_changes(
    case: Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "export"
    path.write_bytes(EXPORT)
    read = case.target.read_active_entity

    def change_on_last_read(spec: TargetFilingSpec) -> EntityIdentity:
        entity = read(spec)
        if case.target.reads == 3:
            path.write_bytes(b"replacement")
        return entity

    monkeypatch.setattr(case.target, "read_active_entity", change_on_last_read)
    assert case.run(path).readback == "matched"
    assert path.read_bytes() != EXPORT
    assert case.target.attachment == EXPORT


@pytest.mark.parametrize(
    "problem",
    [
        "dropped",
        "modified",
        "wrong_entity",
        "wrong_status",
        "offline",
        "empty",
        "malformed",
    ],
)
def test_saved_record_is_read_independently(
    case: Case, tmp_path: Path, problem: str
) -> None:
    def read_again(
        entity: EntityIdentity, digest: str, spec: TargetFilingSpec
    ) -> FilingReadback | None:
        if problem == "dropped":
            (tmp_path / "attachment").unlink()
        elif problem == "modified":
            (tmp_path / "attachment").write_bytes(b"another attachment")
        elif problem == "wrong_entity":
            (tmp_path / "record").write_text(ACCOUNT.model_dump_json())
        elif problem == "wrong_status":
            (tmp_path / "status").write_text("final")
        elif problem == "offline":
            raise OSError("Jane Doe 00042197")
        elif problem == "empty":
            return None
        elif problem == "malformed":
            return case.reopen(entity, digest, spec).model_copy(
                update={"entity": object()}
            )
        return case.reopen(entity, digest, spec)

    case.runner = replace(case.runner, reopen_verifier=read_again)
    receipt = case.run()
    assert receipt.status == "failed_readback"
    assert receipt.readback == (
        "unavailable" if problem in {"offline", "empty", "malformed"} else "mismatch"
    )
    assert case.target.writes == ["fill", "draft"]
    assert "Jane Doe" not in receipt.to_json()
    assert receipt.verify(case.receipts.public_key())


def test_missing_verifier_blocks_before_writing(case: Case) -> None:
    case.runner = replace(case.runner, reopen_verifier=None)
    assert case.run().status == "blocked_missing_verifier"
    assert not case.target.writes


@pytest.mark.parametrize(
    "operation,expected",
    [
        ("read_active_entity", "blocked_entity_mismatch"),
        ("fill_form", "failed_write"),
        ("save_draft", "failed_write"),
        ("click", "blocked_approval"),
        ("reopen", "failed_readback"),
    ],
)
@pytest.mark.parametrize("error", [RuntimeError, FailClosed])
def test_adapter_error_fails_closed(
    case: Case,
    operation: str,
    expected: str,
    error: type[Exception],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: object) -> None:
        raise error("Jane Doe 00042197")

    if operation == "reopen":
        case.runner = replace(case.runner, reopen_verifier=fail)
    else:
        owner = case if operation == "click" else case.target
        monkeypatch.setattr(owner, operation, fail)
    receipt = case.run()
    assert receipt.status == expected
    assert "00042197" not in receipt.to_json()
    assert receipt.verify(case.receipts.public_key())
    assert not case.reopened


def test_uncertain_save_consumes_click_and_never_retries(
    finance: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = finance.click(finance.plan)

    def lost_reply() -> bool:
        finance.target.writes.append("attempt")
        return False

    monkeypatch.setattr(finance.target, "commit_final", lost_reply)

    def attempt() -> str:
        return finance.runner.run(
            finance.plan, EXPORT, request_approval=lambda p: token
        ).status

    assert attempt() == "failed_write"
    assert attempt() == "blocked_approval"
    assert finance.target.writes == ["fill", "attempt"]


def test_receipt_omits_private_inputs_on_success_and_refusal(
    case: Case, finance: Case
) -> None:
    draft = case.run()
    case.target.active = ACCOUNT
    blocked = case.run()
    committed = finance.run()
    for receipt in (draft, blocked, committed):
        raw = receipt.to_json()
        assert set(json.loads(raw)) == {
            "schema_version",
            "authority_tier",
            "artifact_sha256",
            "source_primary_id_sha256",
            "target_primary_id_sha256",
            "checkpoints",
            "readback",
            "signature",
            "status",
        }
        for value in (
            "00042197",
            "1974-03-09",
            "doe",
            "jane",
            "ACCT-940050",
            "INV-22045",
            "Example Supply",
            "review-inbox",
            "Diagnostic report",
            "export-private-7",
            "Web EMR",
            "page_count",
            EXPORT.decode(),
        ):
            assert value.casefold() not in raw.casefold()


def test_offline_verification_rejects_tampering_and_ambiguous_json(case: Case) -> None:
    wire = case.run().to_json()
    public = case.receipts.public_key()
    assert verify_receipt(wire, public)
    body = json.loads(wire)
    signature = bytes.fromhex(body.pop("signature"))
    payload = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    public.verify(signature, b"openadapt.cross-app-transfer/v1/receipt\x00" + payload)
    assert not verify_receipt(wire, Ed25519PrivateKey.generate().public_key())
    for altered in (
        wire.replace("staged_pending_human_sign", "committed_final"),
        wire.replace("pre_card", "pre_save"),
        wire.replace(DIGEST, "0" * 64),
        wire.replace('"matched":true', '"matched":false'),
        wire.replace('"readback":"matched"', '"readback":"unavailable"'),
        '{"extra":"untrusted",' + wire[1:],
        '{"status":"committed_final",' + wire[1:],
        wire[:-3],
    ):
        assert not verify_receipt(altered, public)


def test_immutable_plan_covers_every_filing_choice() -> None:
    fields = {"category": "report"}
    plan = make_plan(fields=fields)
    original = plan.plan_sha256
    fields["category"] = "other"
    assert plan.plan_sha256 == original
    assert plan.filing_spec.required_fields["category"] == "report"
    with pytest.raises(TypeError):
        cast(dict[str, str], plan.filing_spec.required_fields)["category"] = "other"
    with pytest.raises(TypeError):
        cast(dict[str, int], plan.artifact.metadata)["page_count"] = 5
    with pytest.raises(ValidationError):
        plan.artifact.source_entity.display_name = "different"
    assert (
        CrossAppTransferPlan.model_validate_json(plan.model_dump_json()).plan_sha256
        == original
    )
    for field, value in (
        ("target_app", "elsewhere"),
        ("target_surface", "desktop"),
        ("authority_tier", AuthorityTier.COMMIT_FINAL),
        ("route_to", "other"),
        ("supports_native_draft", False),
        ("require_click_approval", False),
        ("required_fields", {"category": "other"}),
    ):
        spec = plan.filing_spec.model_copy(update={field: value})
        assert plan.model_copy(update={"filing_spec": spec}).plan_sha256 != original


@pytest.mark.parametrize(
    "bad",
    [
        {"metadata": {"notes": "Jane Doe"}},
        {"metadata": {"page_count": True}},
        {"metadata": {"item_count": -1}},
        {"metadata": {"item_count": "text"}},
        {"content_sha256": "untrusted"},
        {"byte_size": 0},
        {"max_age_seconds": 0},
        {"captured_at_utc": NOW.replace(tzinfo=None)},
    ],
)
def test_artifact_contract_is_closed(case: Case, bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SourceArtifact.model_validate({**case.plan.artifact.model_dump(), **bad})


def test_strict_authority_and_draft_defaults(case: Case) -> None:
    spec = TargetFilingSpec(
        target_app="Example", target_surface="desktop", supports_native_draft=True
    )
    assert spec.authority_tier is AuthorityTier.STAGE_DRAFT
    assert spec.require_click_approval is True
    for bad in (
        {"authority_tier": "commit_final"},
        {"require_click_approval": 0},
        {"supports_native_draft": "false"},
    ):
        invalid = case.plan.model_copy(
            update={"filing_spec": spec.model_copy(update=bad)}
        )
        with pytest.raises(ValidationError):
            case.runner.run(invalid, EXPORT)
    assert not case.target.writes


def test_default_clock_checks_a_fresh_snapshot(tmp_path: Path) -> None:
    case = Case(tmp_path, make_plan(tier=AuthorityTier.READ_ONLY))
    artifact = case.plan.artifact.model_copy(
        update={"captured_at_utc": datetime.now(UTC)}
    )
    plan = case.plan.model_copy(update={"artifact": artifact})
    runner = CrossAppTransferRunner(target=case.target, receipt_key=case.receipts)
    assert runner.run(plan, EXPORT).status == "read_only"


def test_only_utc_timestamps_are_accepted(case: Case) -> None:
    offset = NOW.astimezone(timezone(timedelta(hours=2)))
    with pytest.raises(ValidationError):
        ClickApprovalToken.issue(case.plan, offset, case.approver)


def test_rejects_wrong_key_roles_before_writing(case: Case) -> None:
    with pytest.raises(TypeError):
        replace(
            case.runner, receipt_key=cast(Ed25519PrivateKey, case.receipts.public_key())
        )
    with pytest.raises(TypeError):
        replace(case.runner, approval_key=cast(Ed25519PublicKey, case.approver))
    assert not case.target.writes


def test_missing_approval_configuration_blocks_writes(
    case: Case, tmp_path: Path
) -> None:
    disabled = tmp_path / "unusable"
    disabled.write_text("This is a file")
    for runner in (
        replace(case.runner, used_approvals=None),
        replace(case.runner, approval_key=None),
        replace(case.runner, used_approvals=disabled),
    ):
        receipt = runner.run(case.plan, EXPORT, request_approval=case.click)
        assert receipt.status == "blocked_approval"
    assert not case.target.writes


def test_unsaved_form_never_uses_an_available_verifier(tmp_path: Path) -> None:
    case = Case(tmp_path, make_plan(native_draft=False))
    assert case.run().status == "staged_pending_human_sign"
    assert case.target.writes == ["fill"]
    assert not case.reopened


def test_final_without_native_drafts_still_requires_readback(finance: Case) -> None:
    spec = finance.plan.filing_spec.model_copy(update={"supports_native_draft": False})
    finance.plan = finance.plan.model_copy(update={"filing_spec": spec})
    assert (
        replace(finance.runner, reopen_verifier=None)
        .run(finance.plan, EXPORT, request_approval=finance.click)
        .status
        == "blocked_missing_verifier"
    )
    assert not finance.target.writes
    assert finance.run().status == "committed_final"
    assert finance.target.writes == ["fill", "final"]
    assert len(finance.reopened) == 1
