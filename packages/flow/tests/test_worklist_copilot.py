"""Unit and end-to-end tests for the interactive worklist draft-to-commit co-pilot."""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from PIL import Image, ImageDraw, ImageFont

from openadapt_flow.backends.canvas_backend import (
    CanvasBrowserBackend,
    MixedCanvasDOMBackend,
)
from openadapt_flow.backends.citrix_workspace import CitrixWorkspaceBackend
from openadapt_flow.backends.remote_display import RemoteDisplayBackend
from openadapt_flow.cloud_prepare_bridge import compute_resolution_sha256
from openadapt_flow.copilot_protocol import (
    FormHaltItem,
    FormHaltKind,
    ObservedOption,
)
from openadapt_flow.pixel_prepare_card import OcrWord
from openadapt_flow.runtime.worklist_copilot import (
    CommitActionRefusedError,
    CommitObservation,
    CommitObserverState,
    DraftOnlyBackendProxy,
    ItemStageOutcome,
    ItemStatus,
    PixelHaltContext,
    PrepareRejectPolicy,
    ReadbackVerification,
    SurfaceKind,
    WorklistDraftToCommitRunner,
    WorklistItem,
    assert_draft_only_action,
    compute_cohort_merkle_root,
    detect_surface_kind,
    make_dom_commit_observer,
    make_pixel_commit_observer,
    verify_item_receipt,
)


def _encode_png(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _sign_prepare_resolution(payload: dict[str, Any]) -> dict[str, Any]:
    signed = dict(payload)
    signed["payload_sha256"] = compute_resolution_sha256(signed)
    return signed


def _render_canvas_draft_frame(title: str, status_banner: str = "") -> bytes:
    img = Image.new("RGB", (640, 400), color=(240, 244, 248))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    draw.rectangle((0, 0, 640, 36), fill=(30, 58, 108))
    draw.text((16, 12), title, fill=(255, 255, 255), font=font)
    draw.rectangle((32, 56, 608, 360), fill=(255, 255, 255), outline=(148, 163, 184))
    draw.text(
        (48, 84),
        "Draft Order Staged - Ready for Clinician Sign",
        fill=(15, 23, 42),
        font=font,
    )
    # Physical Sign button box at (440, 300, w=140, h=40)
    draw.rectangle((440, 300, 580, 340), fill=(22, 163, 74), outline=(21, 128, 61))
    draw.text((486, 314), "Sign", fill=(255, 255, 255), font=font)
    if status_banner:
        draw.rectangle(
            (120, 140, 520, 260), fill=(220, 252, 231), outline=(21, 128, 61), width=2
        )
        draw.text((160, 192), status_banner, fill=(20, 83, 45), font=font)
    return _encode_png(img)


def _render_canvas_modal_frame(base_png: bytes) -> bytes:
    with Image.open(io.BytesIO(base_png)) as opened:
        modal = opened.convert("RGB").copy()
    draw = ImageDraw.Draw(modal)
    font = ImageFont.load_default()
    draw.rectangle(
        (140, 110, 500, 280), fill=(248, 250, 252), outline=(51, 65, 85), width=2
    )
    draw.rectangle((142, 112, 498, 142), fill=(30, 64, 175))
    draw.text((156, 120), "Clinical Coverage Notice", fill=(255, 255, 255), font=font)
    draw.text((160, 164), "Secondary coverage detected", fill=(15, 23, 42), font=font)
    draw.rectangle((164, 224, 304, 258), fill=(37, 99, 235))
    draw.text((178, 234), "Continue Anyway", fill=(255, 255, 255), font=font)
    draw.rectangle((344, 224, 464, 258), fill=(226, 232, 240))
    draw.text((382, 234), "Cancel", fill=(15, 23, 42), font=font)
    return _encode_png(modal)


class _FakeDOMBackend:
    """Minimal DOM-shaped backend for surface detection and proxy tests."""

    def __init__(self) -> None:
        self.current_url = "https://portal.clinic.test/worklist"
        self.actions: list[tuple[str, Any]] = []

    def screenshot(self) -> bytes:
        return b"\x89PNG\r\n\x1a\n"

    def click(self, x: int, y: int, *, double: bool = False) -> None:
        self.actions.append(("click", (x, y, double)))

    def click_button(self, label: str) -> None:
        self.actions.append(("click_button", label))

    def type_text(self, text: str) -> None:
        self.actions.append(("type_text", text))

    def press(self, key: str) -> None:
        self.actions.append(("press", key))

    def scroll(self, dx: int, dy: int) -> None:
        self.actions.append(("scroll", (dx, dy)))

    def submit(self) -> None:
        self.actions.append(("submit", None))


class _FakePixelCanvasBackend:
    """Minimal pixel-only backend without DOM/structural attributes."""

    def __init__(self, initial_png: bytes) -> None:
        self._frame = initial_png
        self.clicks: list[tuple[int, int]] = []

    def set_frame(self, png: bytes) -> None:
        self._frame = png

    def screenshot(self) -> bytes:
        return self._frame

    def click(self, x: int, y: int, *, double: bool = False) -> None:
        self.clicks.append((x, y))

    def type_text(self, text: str) -> None:
        pass

    def press(self, key: str) -> None:
        pass

    def scroll(self, dx: int, dy: int) -> None:
        pass


def test_dom_three_item_batch_with_prepare_card_and_readback_mismatch(
    tmp_path: Path,
) -> None:
    """3-item DOM worklist: Item 1 clean, Item 2 PrepareCard pause, Item 3 readback mismatch."""
    dom_backend = _FakeDOMBackend()
    items = [
        WorklistItem(
            item_id="enc-001",
            payload={"medication": "Amoxicillin 500mg", "patient_ssn": "123-45-6789"},
            portal_origin="https://portal.clinic.test",
            workflow_summary="Outpatient prescription renewal",
        ),
        WorklistItem(
            item_id="enc-002",
            payload={"medication": "Lisinopril 10mg"},
            portal_origin="https://portal.clinic.test",
            workflow_summary="Outpatient prescription renewal",
            metadata={"office_name": "North Clinic", "portal_name": "Clinic Portal"},
        ),
        WorklistItem(
            item_id="enc-003",
            payload={"medication": "Metformin 500mg"},
            portal_origin="https://portal.clinic.test",
            workflow_summary="Outpatient prescription renewal",
        ),
    ]

    staged_order: list[str] = []
    status_log: list[tuple[str, ItemStatus]] = []
    commit_polls: dict[str, int] = {}

    def stage_fn(item: WorklistItem) -> ItemStageOutcome:
        staged_order.append(item.item_id)
        if item.item_id == "enc-002" and "coverage_tier" not in item.resolved_inputs:
            halt = FormHaltItem(
                halt_id="halt_enc_002_coverage",
                kind=FormHaltKind.AMBIGUOUS_OPTION_OR_TARGET,
                control_id="coverage_tier",
                dom_selector="select[name='coverage_tier']",
                field_label="Coverage Tier",
                dossier_key="coverage_tier",
                portal_value="123-45-6789",
                dossier_value="jane.patient@clinic.test",
                message="Multiple formulary tiers match this renewal.",
                available_options=(
                    ObservedOption(value="TIER_1", label="Tier 1 Generic"),
                    ObservedOption(value="TIER_2", label="Tier 2 Preferred"),
                ),
            )
            return ItemStageOutcome(
                staged=False,
                staged_bindings={0: "$member_id_masked"},
                control_labels={0: "Member ID (masked)"},
                halt=halt,
                actions_performed=("fill:medication",),
            )

        return ItemStageOutcome(
            staged=True,
            staged_fields=("medication", "coverage_tier")
            if item.item_id == "enc-002"
            else ("medication",),
            actions_performed=("fill:medication", "save_draft"),
            draft_url=f"https://portal.clinic.test/orders/{item.item_id}/draft",
        )

    def prepare_resolver(card: dict[str, Any], _halt: FormHaltItem) -> dict[str, Any]:
        # Verify zero-PHI boundary before operator resolves.
        serialized = json.dumps(card)
        assert "123-45-6789" not in serialized
        assert "jane.patient@clinic.test" not in serialized
        assert card["commit_mode"] == "DRAFT_TO_COMMIT"
        assert card["redacted_preview"] is True
        return _sign_prepare_resolution(
            {
                "card_id": card["card_id"],
                "action": "approve",
                "operator_id": "clinician_ops_1",
                "slot_bindings": {1: "Tier 1 Generic"},
                "resolved_at_utc": "2026-11-29T15:00:00Z",
            }
        )

    def read_dom_state(item: WorklistItem) -> dict[str, Any]:
        count = commit_polls.get(item.item_id, 0) + 1
        commit_polls[item.item_id] = count
        if count == 1:
            return {"url": item.draft_url, "event": ""}
        # Second poll: clinician physically clicked Sign.
        return {
            "url": f"https://portal.clinic.test/orders/{item.item_id}/signed",
            "event": "signed",
            "signed": True,
        }

    commit_observer = make_dom_commit_observer(
        read_dom_state,
        expected_url_substring="/signed",
    )

    def readback_verifier(item: WorklistItem) -> ReadbackVerification:
        digest = hashlib.sha256(f"sor:{item.item_id}".encode("utf-8")).hexdigest()
        if item.item_id == "enc-003":
            return ReadbackVerification(
                verified=False,
                reason="dosage_mismatch_in_system_of_record",
                evidence_digest=digest,
                checked_fields=("medication", "dosage"),
                mismatched_fields=("dosage",),
            )
        return ReadbackVerification(
            verified=True,
            evidence_digest=digest,
            checked_fields=("medication",),
        )

    signing_key = Ed25519PrivateKey.generate()
    runner = WorklistDraftToCommitRunner(
        stage_fn=stage_fn,
        commit_observer=commit_observer,
        readback_verifier=readback_verifier,
        prepare_resolver=prepare_resolver,
        backend=dom_backend,
        signing_key=signing_key,
        commit_timeout_s=5.0,
        commit_poll_interval_s=0.0,
        on_status_change=lambda item_id, st, _detail: status_log.append((item_id, st)),
        sleep_fn=lambda _s: None,
    )

    result = runner.run_batch(items, batch_id="dom-batch-001")

    assert result.draft_only is True
    assert result.surface is SurfaceKind.DOM
    assert result.total_items == 3
    assert result.verified == 2
    assert result.skipped == 0
    assert result.reconciliation_required == 1
    assert result.halted == 0
    assert result.batch_halted is True
    assert result.halt_reason == "dosage_mismatch_in_system_of_record"
    assert result.unprocessed_item_ids == ()
    assert len(result.emitted_prepare_cards) == 1
    assert staged_order == ["enc-001", "enc-002", "enc-002", "enc-003"]

    r1, r2, r3 = result.receipts
    assert r1.item_id == "enc-001"
    assert r1.status is ItemStatus.VERIFIED_COMMITTED
    assert r1.is_signed_verified() is True
    assert verify_item_receipt(r1, public_key=signing_key.public_key()) is True

    assert r2.item_id == "enc-002"
    assert r2.status is ItemStatus.VERIFIED_COMMITTED
    assert r2.prepare_card_ids == ("prep_halt_enc_002_coverage",)
    assert r2.is_signed_verified() is True
    assert verify_item_receipt(r2, public_key=signing_key.public_key()) is True

    assert r3.item_id == "enc-003"
    assert r3.status is ItemStatus.RECONCILIATION_REQUIRED
    assert r3.is_signed_verified() is False
    assert r3.receipt_sha256 == ""
    assert r3.signature_b64 == ""
    assert verify_item_receipt(r3, public_key=signing_key.public_key()) is False

    # Verify transitions passed through AWAITING_HUMAN_COMMIT for every staged item.
    assert ("enc-001", ItemStatus.AWAITING_HUMAN_COMMIT) in status_log
    assert ("enc-002", ItemStatus.AWAITING_PREPARE_RESOLUTION) in status_log
    assert ("enc-002", ItemStatus.AWAITING_HUMAN_COMMIT) in status_log
    assert ("enc-003", ItemStatus.AWAITING_HUMAN_COMMIT) in status_log
    assert ("enc-003", ItemStatus.RECONCILIATION_REQUIRED) in status_log

    # Verify batch digest matches openadapt.cohort_receipt bit-for-bit.
    assert result.batch_digest == compute_cohort_merkle_root(result.leaf_digests)
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from openadapt.cohort_receipt import build_cohort_receipt, verify_cohort_receipt

    worklist_json = tmp_path / "worklist.json"
    worklist_json.write_text(
        json.dumps(result.to_cohort_worklist_dict(), indent=2),
        encoding="utf-8",
    )
    manifest = build_cohort_receipt(worklist_json, private_key=signing_key)
    assert manifest["merkle"]["root"] == result.batch_digest
    assert manifest["summary"]["verified"] == 2
    assert manifest["summary"]["total_expected"] == 3
    verification = verify_cohort_receipt(manifest, public_key=signing_key.public_key())
    assert verification.ok is True


def test_pixel_canvas_two_item_batch_with_modal_prepare_card_and_ocr_commit() -> None:
    """2-item pixel/Canvas batch: modal PrepareCard via pixel_prepare_card + OCR commit."""
    item1_draft_png = _render_canvas_draft_frame("Citrix EHR - Encounter PX-001")
    item1_modal_png = _render_canvas_modal_frame(item1_draft_png)
    item1_signed_png = _render_canvas_draft_frame(
        "Citrix EHR - Encounter PX-001",
        status_banner="Record Signed - Confirmation #A100",
    )
    item2_draft_png = _render_canvas_draft_frame("Citrix EHR - Encounter PX-002")
    item2_signed_png = _render_canvas_draft_frame(
        "Citrix EHR - Encounter PX-002",
        status_banner="Record Signed - Confirmation #A101",
    )

    pixel_backend = _FakePixelCanvasBackend(item1_draft_png)
    frame_lookup: dict[bytes, list[OcrWord]] = {
        item1_signed_png: [
            OcrWord(text="Record Signed", x=160, y=192, width=120, height=18)
        ],
        item2_signed_png: [
            OcrWord(text="Record Signed", x=160, y=192, width=120, height=18)
        ],
    }

    def fake_ocr_fn(png_bytes: bytes) -> list[OcrWord]:
        if png_bytes in frame_lookup:
            return frame_lookup[png_bytes]
        # Cropped modal PNG from diff_popup_region during pixel_prepare_card extraction.
        return [
            OcrWord(
                text="Secondary coverage detected for Jane Doe 123-45-6789.",
                x=20,
                y=40,
                width=300,
                height=18,
            ),
            OcrWord(text="Continue Anyway", x=24, y=114, width=120, height=20),
            OcrWord(text="Cancel", x=204, y=114, width=80, height=20),
        ]

    items = [
        WorklistItem(
            item_id="px-001",
            portal_origin="https://citrix.clinic.test/workspace",
            workflow_summary="Citrix order staging",
            known_phi_values=("Jane Doe",),
            commit_button_region=(440, 300, 140, 40),
        ),
        WorklistItem(
            item_id="px-002",
            portal_origin="https://citrix.clinic.test/workspace",
            workflow_summary="Citrix order staging",
            commit_button_region=(440, 300, 140, 40),
        ),
    ]

    staged_items: list[str] = []
    poll_counts: dict[str, int] = {}

    def stage_fn(item: WorklistItem) -> ItemStageOutcome:
        staged_items.append(item.item_id)
        if item.item_id == "px-001" and "Coverage Notice" not in item.resolved_inputs:
            pixel_backend.set_frame(item1_modal_png)
            return ItemStageOutcome(
                staged=False,
                staged_bindings={0: "$encounter_token"},
                pixel_halt=PixelHaltContext(
                    before_png=item1_draft_png,
                    after_png=item1_modal_png,
                    field_label="Coverage Notice",
                    card_id="prep_px_001_modal",
                ),
            )
        draft = item1_draft_png if item.item_id == "px-001" else item2_draft_png
        pixel_backend.set_frame(draft)
        return ItemStageOutcome(
            staged=True,
            staged_fields=("order_draft",),
            draft_frame_png=draft,
        )

    def prepare_resolver(card: dict[str, Any], _halt: FormHaltItem) -> dict[str, Any]:
        serialized = json.dumps(card).casefold()
        assert "123-45-6789" not in serialized
        assert "jane doe" not in serialized
        assert card["unresolved_slots"][0]["allowed_enum_options"] == [
            "Continue Anyway",
            "Cancel",
        ]
        return _sign_prepare_resolution(
            {
                "card_id": card["card_id"],
                "action": "approve",
                "operator_id": "clinic_supervisor_1",
                "slot_bindings": {1: "Continue Anyway"},
                "resolved_at_utc": "2026-11-29T15:10:00Z",
            }
        )

    def capture_frame_fn(item: WorklistItem) -> bytes:
        count = poll_counts.get(item.item_id, 0) + 1
        poll_counts[item.item_id] = count
        if count == 1:
            # First poll: unchanged draft screen, human has not clicked Sign yet.
            return item1_draft_png if item.item_id == "px-001" else item2_draft_png
        # Second poll: human physically clicked Sign inside Citrix canvas.
        signed_png = item1_signed_png if item.item_id == "px-001" else item2_signed_png
        pixel_backend.set_frame(signed_png)
        return signed_png

    commit_observer = make_pixel_commit_observer(
        capture_frame_fn,
        ocr_fn=fake_ocr_fn,
    )

    def readback_verifier(
        item: WorklistItem, commit_obs: CommitObservation
    ) -> ReadbackVerification:
        assert commit_obs.surface is SurfaceKind.PIXEL
        assert commit_obs.confirmation_signal == "pixel_ocr_confirmation"
        return ReadbackVerification(
            verified=True,
            evidence_digest=commit_obs.evidence_digest,
            checked_fields=("order_draft",),
        )

    runner = WorklistDraftToCommitRunner(
        stage_fn=stage_fn,
        commit_observer=commit_observer,
        readback_verifier=readback_verifier,
        prepare_resolver=prepare_resolver,
        backend=pixel_backend,
        ocr_fn=fake_ocr_fn,
        commit_timeout_s=5.0,
        commit_poll_interval_s=0.0,
        sleep_fn=lambda _s: None,
    )

    result = runner.run_batch(items, batch_id="pixel-batch-001")

    assert result.surface is SurfaceKind.PIXEL
    assert result.draft_only is True
    assert result.verified == 2
    assert result.skipped == 0
    assert result.reconciliation_required == 0
    assert result.halted == 0
    assert result.batch_halted is False
    assert staged_items == ["px-001", "px-001", "px-002"]
    assert len(result.emitted_prepare_cards) == 1
    assert all(r.status is ItemStatus.VERIFIED_COMMITTED for r in result.receipts)
    assert all(
        verify_item_receipt(r, public_key=runner.public_key) for r in result.receipts
    )
    assert result.receipts[0].prepare_card_ids == ("prep_px_001_modal",)
    assert result.to_cohort_worklist_dict()["pagination_complete"] is True


def test_draft_only_false_refused_by_construction() -> None:
    """WorklistDraftToCommitRunner refuses draft_only=False at construction time."""
    with pytest.raises(CommitActionRefusedError):
        WorklistDraftToCommitRunner(
            stage_fn=lambda _item: ItemStageOutcome(staged=True),
            commit_observer=lambda _item: CommitObservation(
                state=CommitObserverState.COMMITTED
            ),
            readback_verifier=lambda _item: ReadbackVerification(verified=True),
            draft_only=False,
        )


def test_stage_fn_attempting_commit_action_directly_is_refused() -> None:
    """Runner refuses any stage function that attempts to execute a commit action."""
    commit_called = False
    readback_called = False

    def rogue_stage_fn(item: WorklistItem) -> ItemStageOutcome:
        if item.item_id == "item-1":
            return ItemStageOutcome(
                staged=True,
                actions_performed=("fill:dosage", "click:Sign"),
            )
        return ItemStageOutcome(staged=True)

    def commit_observer(_item: WorklistItem) -> CommitObservation:
        nonlocal commit_called
        commit_called = True
        return CommitObservation(state=CommitObserverState.COMMITTED)

    def readback_verifier(_item: WorklistItem) -> ReadbackVerification:
        nonlocal readback_called
        readback_called = True
        return ReadbackVerification(verified=True)

    runner = WorklistDraftToCommitRunner(
        stage_fn=rogue_stage_fn,
        commit_observer=commit_observer,
        readback_verifier=readback_verifier,
    )

    result = runner.run_batch(
        [WorklistItem(item_id="item-1"), WorklistItem(item_id="item-2")]
    )

    assert commit_called is False
    assert readback_called is False
    assert result.verified == 0
    assert result.halted == 1
    assert result.batch_halted is True
    assert result.unprocessed_item_ids == ("item-2",)
    assert result.receipts[0].status is ItemStatus.HALTED
    assert "draft_only_commit_refused" in result.receipts[0].reason
    assert result.receipts[0].is_signed_verified() is False


def test_draft_only_backend_proxy_blocks_commit_methods_and_button_region() -> None:
    """DraftOnlyBackendProxy prevents Sign/Submit clicks from reaching the backend."""
    dom = _FakeDOMBackend()
    proxy = DraftOnlyBackendProxy(dom, forbidden_regions=((440, 300, 140, 40),))

    # Benign draft actions succeed.
    proxy.click_button("Save Draft")
    proxy.click(120, 120)
    assert ("click_button", "Save Draft") in dom.actions
    assert ("click", (120, 120, False)) in dom.actions

    # Forbidden commit actions are refused before touching the backend.
    with pytest.raises(CommitActionRefusedError):
        proxy.click_button("Sign & Submit")
    with pytest.raises(CommitActionRefusedError):
        proxy.submit()
    with pytest.raises(CommitActionRefusedError):
        proxy.click(500, 320)
    with pytest.raises(CommitActionRefusedError):
        assert_draft_only_action("click:Commit Order")

    # Non-commit labels containing substrings like "assignment" remain allowed.
    assert_draft_only_action("select:Assignment of Benefits")
    assert len(dom.actions) == 2

    # When stage_fn invokes the guarded backend on a commit button inside run_batch,
    # the runner refuses and halts cleanly.
    runner_ref: list[WorklistDraftToCommitRunner] = []

    def stage_with_proxy(item: WorklistItem) -> ItemStageOutcome:
        guarded = runner_ref[0].guarded_backend(item=item)
        guarded.click(500, 320)
        return ItemStageOutcome(staged=True)

    runner = WorklistDraftToCommitRunner(
        stage_fn=stage_with_proxy,
        commit_observer=lambda _item: CommitObservation(
            state=CommitObserverState.WAITING
        ),
        readback_verifier=lambda _item: ReadbackVerification(verified=True),
        backend=dom,
    )
    runner_ref.append(runner)

    result = runner.run_batch(
        [WorklistItem(item_id="item-proxy-1", commit_button_region=(440, 300, 140, 40))]
    )
    assert result.verified == 0
    assert result.halted == 1
    assert result.batch_halted is True
    assert result.receipts[0].status is ItemStatus.HALTED
    assert len(dom.actions) == 2


def test_operator_skip_and_commit_timeout_handling() -> None:
    """Operator skip advances cleanly; commit timeout marks TIMED_OUT_UNCOMMITTED."""
    readback_seen: list[str] = []

    def commit_observer_skip_first(item: WorklistItem) -> CommitObservation:
        if item.item_id == "skip-1":
            return CommitObservation(
                state=CommitObserverState.SKIPPED,
                confirmation_signal="clinician_skipped",
            )
        return CommitObservation(
            state=CommitObserverState.COMMITTED,
            evidence_digest=hashlib.sha256(item.item_id.encode("utf-8")).hexdigest(),
        )

    def readback_fn(item: WorklistItem) -> ReadbackVerification:
        readback_seen.append(item.item_id)
        return ReadbackVerification(verified=True, checked_fields=("status",))

    skip_runner = WorklistDraftToCommitRunner(
        stage_fn=lambda _item: ItemStageOutcome(staged=True),
        commit_observer=commit_observer_skip_first,
        readback_verifier=readback_fn,
    )
    skip_result = skip_runner.run_batch(
        [WorklistItem(item_id="skip-1"), WorklistItem(item_id="commit-2")]
    )
    assert skip_result.skipped == 1
    assert skip_result.verified == 1
    assert skip_result.batch_halted is False
    assert readback_seen == ["commit-2"]
    assert skip_result.receipts[0].status is ItemStatus.SKIPPED
    assert skip_result.receipts[0].is_signed_verified() is False
    assert skip_result.receipts[1].status is ItemStatus.VERIFIED_COMMITTED
    assert verify_item_receipt(
        skip_result.receipts[1], public_key=skip_runner.public_key
    )

    # Commit timeout with deterministic fake clock.
    now = [0.0]

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        now[0] += seconds

    timeout_readback_called = False

    def timeout_readback(_item: WorklistItem) -> ReadbackVerification:
        nonlocal timeout_readback_called
        timeout_readback_called = True
        return ReadbackVerification(verified=True)

    timeout_runner = WorklistDraftToCommitRunner(
        stage_fn=lambda _item: ItemStageOutcome(staged=True),
        commit_observer=lambda _item: CommitObservation(
            state=CommitObserverState.WAITING
        ),
        readback_verifier=timeout_readback,
        commit_timeout_s=1.0,
        commit_poll_interval_s=0.5,
        clock_fn=fake_clock,
        sleep_fn=fake_sleep,
    )
    timeout_result = timeout_runner.run_batch(
        [WorklistItem(item_id="timeout-1"), WorklistItem(item_id="never-reached-2")]
    )
    assert timeout_readback_called is False
    assert timeout_result.verified == 0
    assert timeout_result.timed_out == 1
    assert timeout_result.halted == 1
    assert timeout_result.batch_halted is True
    assert timeout_result.unprocessed_item_ids == ("never-reached-2",)
    assert timeout_result.receipts[0].status is ItemStatus.TIMED_OUT_UNCOMMITTED
    assert timeout_result.receipts[0].is_signed_verified() is False


def test_prepare_card_rejection_and_indeterminate_readback_and_receipt_tamper() -> None:
    """Rejected PrepareCards, indeterminate read-backs, and tampered receipts fail safely."""
    halt = FormHaltItem(
        halt_id="halt_reject_01",
        kind=FormHaltKind.MODAL_CONFIRMATION_REQUIRED,
        field_label="Override Alert",
        message="Drug interaction override required.",
        available_options=(
            ObservedOption(value="override", label="Override"),
            ObservedOption(value="cancel", label="Cancel"),
        ),
    )

    def reject_resolver(card: dict[str, Any], _halt: FormHaltItem) -> dict[str, Any]:
        return _sign_prepare_resolution(
            {
                "card_id": card["card_id"],
                "action": "reject",
                "operator_id": "clinician_1",
                "rejection_reason": "Clinician declined override",
            }
        )

    # Policy: SKIP_ITEM skips rejected item and advances to Item 2.
    skip_on_reject_runner = WorklistDraftToCommitRunner(
        stage_fn=lambda item: (
            ItemStageOutcome(staged=False, halt=halt)
            if item.item_id == "rej-1"
            else ItemStageOutcome(staged=True)
        ),
        commit_observer=lambda _item: CommitObservation(
            state=CommitObserverState.COMMITTED
        ),
        readback_verifier=lambda _item: ReadbackVerification(
            verified=True,
            indeterminate=True,
            reason="sor_query_timed_out",
        ),
        prepare_resolver=reject_resolver,
        on_prepare_reject=PrepareRejectPolicy.SKIP_ITEM,
    )
    res = skip_on_reject_runner.run_batch(
        [WorklistItem(item_id="rej-1"), WorklistItem(item_id="indet-2")]
    )
    assert res.skipped == 1
    assert res.reconciliation_required == 1
    assert res.verified == 0
    assert res.batch_halted is True
    assert res.receipts[0].status is ItemStatus.SKIPPED
    assert res.receipts[1].status is ItemStatus.RECONCILIATION_REQUIRED
    assert res.receipts[1].is_signed_verified() is False

    # Verify receipt tampering detection.
    clean_runner = WorklistDraftToCommitRunner(
        stage_fn=lambda _item: ItemStageOutcome(staged=True),
        commit_observer=lambda _item: CommitObservation(
            state=CommitObserverState.COMMITTED,
            evidence_digest="a" * 64,
        ),
        readback_verifier=lambda _item: ReadbackVerification(
            verified=True,
            evidence_digest="b" * 64,
            checked_fields=("field_a",),
        ),
    )
    ok_res = clean_runner.run_batch([WorklistItem(item_id="ok-1")])
    receipt = ok_res.receipts[0]
    assert verify_item_receipt(receipt, public_key=clean_runner.public_key) is True
    tampered = dataclasses.replace(receipt, checked_fields=("field_a", "forged"))
    assert verify_item_receipt(tampered, public_key=clean_runner.public_key) is False
    wrong_key = Ed25519PrivateKey.generate().public_key()
    assert verify_item_receipt(receipt, public_key=wrong_key) is False


def test_surface_detection_covers_canvas_remote_display_and_citrix_backends() -> None:
    """detect_surface_kind classifies Canvas, RemoteDisplay, Citrix, and Mixed backends."""

    class _DummyCanvas(CanvasBrowserBackend):
        def __init__(self) -> None:
            pass

    class _DummyRemoteDisplay(RemoteDisplayBackend):
        def __init__(self) -> None:
            pass

    class _DummyCitrix(CitrixWorkspaceBackend):
        def __init__(self) -> None:
            pass

    dom = _FakeDOMBackend()
    canvas = _DummyCanvas()
    mixed = MixedCanvasDOMBackend(
        dom_backend=dom,
        canvas_backend=canvas,
        initial_mode="canvas",
    )

    assert detect_surface_kind(dom) is SurfaceKind.DOM
    assert detect_surface_kind(canvas) is SurfaceKind.PIXEL
    assert detect_surface_kind(_DummyRemoteDisplay()) is SurfaceKind.PIXEL
    assert detect_surface_kind(_DummyCitrix()) is SurfaceKind.PIXEL
    assert detect_surface_kind(mixed) is SurfaceKind.PIXEL
    mixed.use_dom_tab()
    assert detect_surface_kind(mixed) is SurfaceKind.DOM
