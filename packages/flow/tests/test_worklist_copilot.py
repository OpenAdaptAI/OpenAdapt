"""Unit and end-to-end tests for the interactive worklist draft-to-commit co-pilot."""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import sys
from pathlib import Path
from typing import Any, Sequence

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
    is_forbidden_commit_action,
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
            confirmed_item_id=item.item_id,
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
    assert result.unprocessed_item_refs == ()
    assert len(result.emitted_prepare_cards) == 1
    assert staged_order == ["enc-001", "enc-002", "enc-002", "enc-003"]

    r1, r2, r3 = result.receipts
    assert r1.item_ref == runner.item_ref("enc-001")
    assert r1.identity_basis == ("item_id",)
    assert r1.status is ItemStatus.VERIFIED_COMMITTED
    assert r1.is_signed_verified() is True
    assert verify_item_receipt(r1, public_key=signing_key.public_key()) is True

    assert r2.item_ref == runner.item_ref("enc-002")
    assert r2.status is ItemStatus.VERIFIED_COMMITTED
    assert r2.prepare_card_ids == ("prep_halt_enc_002_coverage",)
    assert r2.is_signed_verified() is True
    assert verify_item_receipt(r2, public_key=signing_key.public_key()) is True

    assert r3.item_ref == runner.item_ref("enc-003")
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
    cohort_text = json.dumps(result.to_cohort_worklist_dict(), indent=2)
    for raw_id in ("enc-001", "enc-002", "enc-003"):
        assert raw_id not in cohort_text
        assert raw_id not in json.dumps([r.to_dict() for r in result.receipts])
    worklist_json.write_text(cohort_text, encoding="utf-8")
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
            evidence_digest=hashlib.sha256(b"sor:" + item.item_id.encode()).hexdigest(),
            checked_fields=("order_draft",),
            confirmed_item_id=item.item_id,
        )

    runner = WorklistDraftToCommitRunner(
        stage_fn=stage_fn,
        commit_observer=commit_observer,
        readback_verifier=readback_verifier,
        prepare_resolver=prepare_resolver,
        backend=pixel_backend,
        signing_key=Ed25519PrivateKey.generate(),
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


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _committed(item: WorklistItem) -> CommitObservation:
    return CommitObservation(
        state=CommitObserverState.COMMITTED,
        evidence_digest=_digest(f"commit:{item.item_id}"),
    )


def _good_readback(item: WorklistItem, *_args: Any) -> ReadbackVerification:
    return ReadbackVerification(
        verified=True,
        evidence_digest=_digest(f"sor:{item.item_id}"),
        checked_fields=("status",),
        confirmed_item_id=item.item_id,
    )


def _runner(**kwargs: Any) -> WorklistDraftToCommitRunner:
    kwargs.setdefault("stage_fn", lambda _item: ItemStageOutcome(staged=True))
    kwargs.setdefault("commit_observer", _committed)
    kwargs.setdefault("readback_verifier", _good_readback)
    kwargs.setdefault("signing_key", Ed25519PrivateKey.generate())
    kwargs.setdefault("commit_poll_interval_s", 0.0)
    kwargs.setdefault("sleep_fn", lambda _s: None)
    return WorklistDraftToCommitRunner(**kwargs)


def test_draft_only_false_refused_by_construction() -> None:
    """WorklistDraftToCommitRunner refuses draft_only=False at construction time."""
    with pytest.raises(CommitActionRefusedError):
        _runner(draft_only=False)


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

    def commit_observer(item: WorklistItem) -> CommitObservation:
        nonlocal commit_called
        commit_called = True
        return _committed(item)

    def readback_verifier(item: WorklistItem) -> ReadbackVerification:
        nonlocal readback_called
        readback_called = True
        return _good_readback(item)

    runner = _runner(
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
    assert result.unprocessed_item_refs == (runner.item_ref("item-2"),)
    assert result.receipts[0].status is ItemStatus.HALTED
    assert "draft_only_commit_refused" in result.receipts[0].reason
    assert result.receipts[0].is_signed_verified() is False


def test_draft_only_backend_proxy_blocks_commit_methods_and_button_region() -> None:
    """DraftOnlyBackendProxy prevents Sign/Submit clicks from reaching the backend."""
    dom = _FakeDOMBackend()
    proxy = DraftOnlyBackendProxy(
        dom,
        forbidden_regions=((440, 300, 140, 40),),
        allowed_click_regions=((100, 100, 50, 50),),
    )

    # Benign draft actions succeed.
    proxy.click_button("Save Draft")
    proxy.click(120, 120)
    assert ("click_button", "Save Draft") in dom.actions
    assert ("click", (120, 120, False)) in dom.actions
    assert proxy.action_log == ("click_button:Save Draft", "click:120,120")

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

    # When stage_fn uses the guarded backend it is handed on a commit button,
    # the runner refuses and halts cleanly.
    def stage_with_proxy(
        item: WorklistItem, guarded: DraftOnlyBackendProxy
    ) -> ItemStageOutcome:
        guarded.click(500, 320)
        return ItemStageOutcome(staged=True)

    runner = _runner(stage_fn=stage_with_proxy, backend=dom)
    result = runner.run_batch(
        [WorklistItem(item_id="item-proxy-1", commit_button_region=(440, 300, 140, 40))]
    )
    assert result.verified == 0
    assert result.halted == 1
    assert result.batch_halted is True
    assert result.receipts[0].status is ItemStatus.HALTED
    assert len(dom.actions) == 2


def test_operator_skip_and_commit_timeout_handling() -> None:
    """Operator skip advances cleanly; a commit timeout is UNKNOWN_TIMEOUT and halts."""
    readback_seen: list[str] = []

    def commit_observer_skip_first(item: WorklistItem) -> CommitObservation:
        if item.item_id == "skip-1":
            return CommitObservation(
                state=CommitObserverState.SKIPPED,
                confirmation_signal="clinician_skipped",
            )
        return _committed(item)

    def readback_fn(item: WorklistItem) -> ReadbackVerification:
        readback_seen.append(item.item_id)
        return _good_readback(item)

    skip_runner = _runner(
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

    staged: list[str] = []
    timeout_readback_called = False

    def stage_fn(item: WorklistItem) -> ItemStageOutcome:
        staged.append(item.item_id)
        return ItemStageOutcome(staged=True)

    def timeout_readback(item: WorklistItem) -> ReadbackVerification:
        nonlocal timeout_readback_called
        timeout_readback_called = True
        return _good_readback(item)

    timeout_runner = _runner(
        stage_fn=stage_fn,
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
    # The next draft is never staged while the first one is unresolved.
    assert staged == ["timeout-1"]
    assert timeout_result.verified == 0
    assert timeout_result.timed_out == 1
    assert timeout_result.reconciliation_required == 1
    assert timeout_result.halted == 0
    assert timeout_result.batch_halted is True
    assert timeout_result.unprocessed_item_refs == (
        timeout_runner.item_ref("never-reached-2"),
    )
    receipt = timeout_result.receipts[0]
    assert receipt.status is ItemStatus.UNKNOWN_TIMEOUT
    assert receipt.reason.startswith("commit_outcome_unknown")
    assert receipt.is_signed_verified() is False
    cohort = timeout_result.to_cohort_worklist_dict()
    assert cohort["items"][0]["status"] == "reconciliation_required"
    assert timeout_runner.journal_status("timeout-1") is ItemStatus.UNKNOWN_TIMEOUT

    # A rerun on the same runner does not stage the unresolved item again.
    rerun = timeout_runner.run_batch([WorklistItem(item_id="timeout-1")])
    assert staged == ["timeout-1"]
    assert rerun.receipts[0].status is ItemStatus.RECONCILIATION_REQUIRED
    assert rerun.batch_halted is True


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
    skip_on_reject_runner = _runner(
        stage_fn=lambda item: (
            ItemStageOutcome(staged=False, halt=halt)
            if item.item_id == "rej-1"
            else ItemStageOutcome(staged=True)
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
    clean_runner = _runner()
    ok_res = clean_runner.run_batch([WorklistItem(item_id="ok-1")])
    receipt = ok_res.receipts[0]
    assert verify_item_receipt(receipt, public_key=clean_runner.public_key) is True
    tampered = dataclasses.replace(receipt, checked_fields=("status", "forged"))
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


# --- Grok probes: commit observers -------------------------------------------


# Box of the status banner drawn by ``_render_canvas_draft_frame``; it lies
# inside the region that changes when the banner appears.
_BANNER_BOX = (160, 192, 240, 18)


def _pixel_probe(
    ocr_text: str,
    *,
    draft_png: bytes | None,
    draft_ocr: Sequence[OcrWord] = (),
    word_box: tuple[int, int, int, int] = _BANNER_BOX,
    extra_words: Sequence[OcrWord] = (),
) -> CommitObservation:
    """Observe a frame where a banner showing ``ocr_text`` has appeared.

    The OCR stub returns ``draft_ocr`` for the draft frame and ``ocr_text`` at
    ``word_box`` (plus ``extra_words``) for the changed frame.
    """
    draft = draft_png or _render_canvas_draft_frame("Citrix EHR - Encounter PX-009")
    changed = _render_canvas_draft_frame(
        "Citrix EHR - Encounter PX-009", status_banner=ocr_text
    )
    x, y, w, h = word_box

    def ocr_fn(png: bytes) -> list[OcrWord]:
        if png == changed:
            word = OcrWord(text=ocr_text, x=x, y=y, width=w, height=h)
            return [word, *extra_words]
        return list(draft_ocr)

    observer = make_pixel_commit_observer(lambda _item: changed, ocr_fn=ocr_fn)
    return observer(WorklistItem(item_id="px-009", draft_frame_png=draft))


@pytest.mark.parametrize(
    "ocr_text",
    [
        "Unsigned draft",
        "Assigned to: Dr A",
        "Not submitted",
        "Unsaved changes",
        "Uncommitted",
        "Order isn't signed yet",
        "Draft saved",
        "Signed draft",
        "Pending signature - signed copy not on file",
    ],
)
def test_pixel_observer_rejects_negations_and_substrings(ocr_text: str) -> None:
    """Negated or substring matches on a changed frame never report COMMITTED."""
    obs = _pixel_probe(ocr_text, draft_png=None)
    assert obs.state is not CommitObserverState.COMMITTED
    assert obs.state is CommitObserverState.WAITING


def test_pixel_observer_commits_on_whole_word_confirmation() -> None:
    """A whole-word confirmation on a changed frame still reports COMMITTED."""
    obs = _pixel_probe("Record Signed - Confirmation #A100", draft_png=None)
    assert obs.state is CommitObserverState.COMMITTED
    assert obs.evidence_digest


@pytest.mark.parametrize(
    "ocr_text",
    [
        # Pre-commit prompts: a question, a future or modal form, a control.
        "Are you sure this should be signed? Confirm",
        "This note will be signed. Continue?",
        "Note will be signed by Dr A",
        "Note to be signed by attending",
        "Order would be submitted",
        "Record signed - click OK to finish",
        "Sign record: Signed Cancel",
        # Tooltips and hints.
        "Help: once signed the note is locked",
        "Tip: signed notes cannot be edited",
        # History rows that change or scroll into view.
        "Signed by Dr B on 11/02 (previous visit)",
        "Older note: signed by Dr C",
        "Last signed 11/01 by Dr B",
        "Prior encounter committed",
    ],
)
def test_pixel_observer_refuses_prompts_tooltips_and_history(ocr_text: str) -> None:
    """A newly changed region that reads as a prompt, hint or history waits."""
    obs = _pixel_probe(ocr_text, draft_png=None)
    assert obs.state is CommitObserverState.WAITING
    assert not obs.evidence_digest


def test_pixel_observer_reads_only_the_changed_region() -> None:
    """A confirmation outside the changed region, or with no box, never counts."""
    tooltip = OcrWord(text="Record Signed", x=48, y=300, width=120, height=18)
    # The banner changed (an unrelated "Loading" notice); "Record Signed" is a
    # tooltip somewhere else on the frame.
    elsewhere = _pixel_probe("Loading", draft_png=None, extra_words=(tooltip,))
    assert elsewhere.state is CommitObserverState.WAITING
    # A toast drawn in the banner but reported with no box cannot be placed.
    no_box = _pixel_probe("Record Signed", draft_png=None, word_box=(0, 0, 0, 0))
    assert no_box.state is CommitObserverState.WAITING
    # A box that spills outside the changed region does not count either.
    spill = _pixel_probe("Record Signed", draft_png=None, word_box=(160, 192, 480, 18))
    assert spill.state is CommitObserverState.WAITING


def test_pixel_observer_ignores_phrases_already_on_the_draft_frame() -> None:
    """A phrase the draft frame already showed is not evidence of a new commit."""
    history = OcrWord(
        text="Signed by Dr B on 11/02", x=160, y=192, width=200, height=18
    )
    rerendered = _pixel_probe("Signed by Dr B", draft_png=None, draft_ocr=(history,))
    assert rerendered.state is CommitObserverState.WAITING

    # Fail closed: when the draft frame already shows the phrase anywhere, the
    # observer cannot tell a new commit from old text and keeps waiting. The
    # runner turns that into UNKNOWN_TIMEOUT, never a commit.
    signed_in = OcrWord(text="Signed in as Dr A", x=480, y=12, width=120, height=12)
    banner = _pixel_probe("Record Signed", draft_png=None, draft_ocr=(signed_in,))
    assert banner.state is CommitObserverState.WAITING


def test_pixel_observer_commits_on_new_confirmation_in_changed_region() -> None:
    """A new, plain confirmation in the changed region still reports COMMITTED."""
    title = OcrWord(
        text="Citrix EHR - Encounter PX-009", x=16, y=12, width=180, height=12
    )
    for text in (
        "Record Signed",
        "Record signed - Confirmation #A100",
        "Order submitted",
    ):
        obs = _pixel_probe(text, draft_png=None, draft_ocr=(title,))
        assert obs.state is CommitObserverState.COMMITTED, text
        assert obs.confirmation_signal == "pixel_ocr_confirmation"
        assert obs.evidence_digest


@pytest.mark.parametrize(
    "ocr_text",
    [
        # History rows with no keyword from the history list (Grok, #2778).
        "Signed by Dr B on 11/02",
        "Recently signed by Dr B",
        "Yesterday's note signed",
        "Note signed 11/02",
        # The same row as the local OCR engine read it, with "Yesterday" split.
        "Yeste rday's note signed",
        # Other history shapes: a time, a weekday, a month, "ago", a year.
        "Note committed 11/29 14:02",
        "Signed Mon",
        "Order submitted Nov 2",
        "Signed 2 days ago",
        "Record signed 2025",
        # A signer named after the phrase, or named without "by".
        "Record signed by Dr A",
        "Dr B signed note",
        "Note signed - Dr B",
        "Signed: Dr B",
        "Signed (Dr B)",
        "Signed by user B",
        # Parts of the day, compact ages and compact dates.
        "Note signed this morning",
        "Note signed this afternoon",
        "Signed 3h",
        "Signed 2d",
        "Note signed 2wk",
        "Signed 02Nov",
        "Signed Nov2",
        "Note signed 11 02",
        "Signed wk 48",
    ],
)
def test_pixel_observer_refuses_history_shaped_lines(ocr_text: str) -> None:
    """A dated, relative-day or "by <name>" line in the region waits."""
    obs = _pixel_probe(ocr_text, draft_png=None)
    assert obs.state is CommitObserverState.WAITING
    assert not obs.evidence_digest


@pytest.mark.parametrize(
    "ocr_text",
    [
        "Record signed\uff1f",  # fullwidth question mark
        "Record signed\ufe56",  # small question mark
        "Record signed\u2e2e",  # reversed question mark
        "\u00bfRecord signed",  # inverted question mark
        "Record signed\u037e",  # Greek question mark
        "Record signed\u2047",  # double question mark
    ],
)
def test_pixel_observer_treats_unicode_question_marks_as_questions(
    ocr_text: str,
) -> None:
    """Question-mark variants OCR may return count as a question."""
    obs = _pixel_probe(ocr_text, draft_png=None)
    assert obs.state is CommitObserverState.WAITING


def _list_slots(size: tuple[int, int]) -> int:
    return (size[1] - 56 - 40) // 30


def _render_list_frame(
    rows: Sequence[str],
    *,
    first_row: int,
    striped: bool = True,
    size: tuple[int, int] = (640, 400),
) -> bytes:
    """A chart list scrolled to ``first_row``, with or without row stripes."""
    width, height = size
    img = Image.new("RGB", size, color=(240, 244, 248))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    draw.rectangle((0, 0, width, 36), fill=(30, 58, 108))
    draw.text((16, 12), "Encounter history", fill=(255, 255, 255), font=font)
    for slot in range(_list_slots(size)):
        idx = first_row + slot
        top = 56 + slot * 30
        fill = (226, 232, 240) if striped and idx % 2 else (255, 255, 255)
        draw.rectangle((32, top, width - 32, top + 29), fill=fill)
        if idx < len(rows):
            draw.text((48, top + 10), rows[idx], fill=(15, 23, 42), font=font)
    return _encode_png(img)


def _list_words(
    rows: Sequence[str], *, first_row: int, size: tuple[int, int]
) -> list[OcrWord]:
    """The word boxes a faithful OCR engine returns for ``_render_list_frame``."""
    font = ImageFont.load_default()
    words = []
    for slot in range(_list_slots(size)):
        idx = first_row + slot
        if idx < len(rows):
            left, top, right, bottom = font.getbbox(rows[idx])
            words.append(
                OcrWord(
                    text=rows[idx],
                    x=48 + int(left),
                    y=56 + slot * 30 + 10 + int(top),
                    width=int(right - left),
                    height=int(bottom - top),
                )
            )
    return words


def _scroll_probe(
    rows: Sequence[str], *, striped: bool, size: tuple[int, int]
) -> CommitObservation:
    draft = _render_list_frame(rows, first_row=0, striped=striped, size=size)
    scrolled = _render_list_frame(rows, first_row=1, striped=striped, size=size)
    words = {
        draft: _list_words(rows, first_row=0, size=size),
        scrolled: _list_words(rows, first_row=1, size=size),
    }
    observer = make_pixel_commit_observer(
        lambda _item: scrolled, ocr_fn=lambda png: words.get(png, [])
    )
    return observer(WorklistItem(item_id="px-011", draft_frame_png=draft))


@pytest.mark.parametrize("striped", [True, False], ids=["zebra", "white-rows"])
@pytest.mark.parametrize("size", [(640, 400), (1920, 1080)], ids=["640", "1920"])
@pytest.mark.parametrize(
    "new_row", ["Older note signed", "Progress note for encounter signed"]
)
def test_pixel_observer_refuses_a_scrolled_list(
    striped: bool, size: tuple[int, int], new_row: str
) -> None:
    """A scroll that brings an older signed row into view is not a commit.

    Without stripes each row changes on its own, so the largest changed
    cluster is one row; the whole-frame checks still see a scroll.
    """
    slots = _list_slots(size)
    rows = [f"Note {chr(65 + n % 26)}" for n in range(slots)] + [new_row]
    assert _scroll_probe(rows, striped=striped, size=size).state is (
        CommitObserverState.WAITING
    )


def test_pixel_observer_refuses_a_scroll_ocr_cannot_read() -> None:
    """A scroll still waits when OCR reads only the newly visible row."""
    size = (640, 400)
    rows = [f"Note {chr(65 + n)}" for n in range(_list_slots(size))]
    rows.append("Progress note for encounter signed")
    draft = _render_list_frame(rows, first_row=0, striped=False, size=size)
    scrolled = _render_list_frame(rows, first_row=1, striped=False, size=size)
    last = _list_words(rows, first_row=1, size=size)[-1]
    observer = make_pixel_commit_observer(
        lambda _item: scrolled,
        ocr_fn=lambda png: [last] if png == scrolled else [],
    )
    obs = observer(WorklistItem(item_id="px-012", draft_frame_png=draft))
    assert obs.state is CommitObserverState.WAITING


def test_pixel_observer_needs_the_confirmation_to_be_the_only_change() -> None:
    """A second large change elsewhere (a greyed-out button) makes it wait."""
    draft = _render_canvas_draft_frame("Citrix EHR - Encounter PX-013")
    signed = _render_canvas_draft_frame(
        "Citrix EHR - Encounter PX-013", status_banner="Record Signed"
    )
    with Image.open(io.BytesIO(signed)) as opened:
        img = opened.convert("RGB").copy()
    ImageDraw.Draw(img).rectangle((440, 300, 580, 340), fill=(148, 163, 184))
    both = _encode_png(img)
    banner = OcrWord(text="Record Signed", x=160, y=192, width=78, height=11)
    for frame, expected in (
        (signed, CommitObserverState.COMMITTED),
        (both, CommitObserverState.WAITING),
    ):
        observer = make_pixel_commit_observer(
            lambda _item, f=frame: f,
            ocr_fn=lambda png, f=frame: [banner] if png == f else [],
        )
        obs = observer(WorklistItem(item_id="px-013", draft_frame_png=draft))
        assert obs.state is expected


def test_pixel_observer_refuses_list_shaped_regions() -> None:
    """Three or more text lines in a small changed region read as a list."""
    rows = (
        OcrWord(text="Note A", x=160, y=150, width=60, height=12),
        OcrWord(text="Note B", x=160, y=230, width=60, height=12),
    )
    listed = _pixel_probe("Note signed", draft_png=None, extra_words=rows)
    assert listed.state is CommitObserverState.WAITING

    # A confirmation with one detail line is two lines and still commits.
    detail = OcrWord(text="Confirmation #A100", x=160, y=214, width=140, height=18)
    banner = _pixel_probe("Record Signed", draft_png=None, extra_words=(detail,))
    assert banner.state is CommitObserverState.COMMITTED


def test_pixel_observer_skip_needs_the_same_evidence() -> None:
    """A skip prompt waits; a plain new skip notice reports SKIPPED."""
    assert (
        _pixel_probe("Item skipped?", draft_png=None).state
        is CommitObserverState.WAITING
    )
    assert (
        _pixel_probe("Item will be skipped", draft_png=None).state
        is CommitObserverState.WAITING
    )
    assert (
        _pixel_probe("Item skipped", draft_png=None).state
        is CommitObserverState.SKIPPED
    )


def test_pixel_observer_requires_draft_frame_and_a_frame_change() -> None:
    """No draft frame raises; an unchanged draft frame never reports COMMITTED."""
    unchanged = _render_canvas_draft_frame("EHR", status_banner="Record Signed")
    observer = make_pixel_commit_observer(
        lambda _item: unchanged,
        ocr_fn=lambda _png: [
            OcrWord(text="Record Signed", x=0, y=0, width=1, height=1)
        ],
    )
    with pytest.raises(ValueError, match="draft_frame_png"):
        observer(WorklistItem(item_id="px-010"))
    same = observer(WorklistItem(item_id="px-010", draft_frame_png=unchanged))
    assert same.state is CommitObserverState.WAITING

    # Inside the runner a missing draft frame is a reconciliation, not a commit.
    runner = _runner(
        surface_kind=SurfaceKind.PIXEL,
        commit_observer=observer,
    )
    result = runner.run_batch([WorklistItem(item_id="px-010")])
    assert result.verified == 0
    assert result.receipts[0].status is ItemStatus.RECONCILIATION_REQUIRED
    assert result.receipts[0].reason == "commit_observer_error:ValueError"


def test_dom_observer_requires_transition_away_from_draft_url() -> None:
    """A URL substring already in the draft URL, or an event with no navigation, waits."""
    draft_url = "https://emr.test/encounter/42/edit"
    state: dict[str, Any] = {"url": draft_url}
    observer = make_dom_commit_observer(
        lambda _item: state, expected_url_substring="/encounter/"
    )
    item = WorklistItem(item_id="enc-42", draft_url=draft_url)

    assert observer(item).state is CommitObserverState.WAITING
    state.update(event="signed", signed=True)
    assert observer(item).state is CommitObserverState.WAITING
    state.update(url=draft_url + "#tab2")
    assert observer(item).state is CommitObserverState.WAITING
    # Navigating to another encounter matches the substring, but so did the draft.
    state.clear()
    state.update(url="https://emr.test/encounter/43/edit")
    assert observer(item).state is CommitObserverState.WAITING

    state.update(url="https://emr.test/encounter/42/view", event="signed")
    committed = observer(item)
    assert committed.state is CommitObserverState.COMMITTED
    assert committed.evidence_digest

    with pytest.raises(ValueError, match="draft_url"):
        observer(WorklistItem(item_id="enc-43"))

    signed_observer = make_dom_commit_observer(
        lambda _item: {"url": "https://emr.test/encounter/42/signed"},
        expected_url_substring="/signed",
    )
    assert signed_observer(item).state is CommitObserverState.COMMITTED


# --- Grok probes: VERIFIED_COMMITTED needs evidence and identity -------------


@pytest.mark.parametrize(
    ("commit_digest", "readback", "reason"),
    [
        (
            "c" * 64,
            ReadbackVerification(verified=True, evidence_digest="r" * 64),
            "readback_checked_fields_missing",
        ),
        (
            "c" * 64,
            ReadbackVerification(
                verified=True, evidence_digest="r" * 64, checked_fields=("dose",)
            ),
            "readback_identity_unconfirmed",
        ),
        (
            "c" * 64,
            ReadbackVerification(
                verified=True,
                evidence_digest="r" * 64,
                checked_fields=("dose",),
                confirmed_item_id="enc-OTHER",
            ),
            "readback_identity_mismatch:item_id",
        ),
        (
            "c" * 64,
            ReadbackVerification(
                verified=True,
                evidence_digest="r" * 64,
                checked_fields=("dose",),
                confirmed_record_key="MRN-999",
            ),
            "readback_identity_mismatch:record_key",
        ),
        (
            "",
            ReadbackVerification(
                verified=True,
                evidence_digest="r" * 64,
                checked_fields=("dose",),
                confirmed_item_id="enc-7",
            ),
            "commit_evidence_digest_missing",
        ),
        (
            "c" * 64,
            ReadbackVerification(
                verified=True, checked_fields=("dose",), confirmed_item_id="enc-7"
            ),
            "readback_evidence_digest_missing",
        ),
    ],
)
def test_verified_receipt_requires_fields_identity_and_digests(
    commit_digest: str, readback: ReadbackVerification, reason: str
) -> None:
    """Each missing piece of evidence or identity blocks a VERIFIED_COMMITTED receipt."""
    runner = _runner(
        commit_observer=lambda _item: CommitObservation(
            state=CommitObserverState.COMMITTED, evidence_digest=commit_digest
        ),
        readback_verifier=lambda _item: readback,
    )
    result = runner.run_batch([WorklistItem(item_id="enc-7", record_key="MRN-7")])
    receipt = result.receipts[0]
    assert result.verified == 0
    assert receipt.status is ItemStatus.RECONCILIATION_REQUIRED
    assert receipt.reason == reason
    assert receipt.signature_b64 == ""
    assert verify_item_receipt(receipt, public_key=runner.public_key) is False


def test_record_key_identity_is_hashed_into_the_signed_receipt() -> None:
    """A confirmed record key mints a receipt binding its keyed hash, not the raw key."""
    runner = _runner(
        identity_key=b"k" * 32,
        readback_verifier=lambda item: ReadbackVerification(
            verified=True,
            evidence_digest=_digest("sor"),
            checked_fields=("dose",),
            confirmed_record_key=item.record_key,
        ),
    )
    result = runner.run_batch([WorklistItem(item_id="enc-8", record_key="MRN-12345")])
    receipt = result.receipts[0]
    assert receipt.status is ItemStatus.VERIFIED_COMMITTED
    assert receipt.identity_basis == ("record_key",)
    assert receipt.record_key_hash
    assert "MRN-12345" not in json.dumps(receipt.to_dict())
    assert verify_item_receipt(receipt, public_key=runner.public_key) is True
    forged = dataclasses.replace(receipt, record_key_hash="0" * 64)
    assert verify_item_receipt(forged, public_key=runner.public_key) is False


# --- Grok probes: verify_item_receipt pins the key ---------------------------


def test_verify_item_receipt_rejects_self_embedded_attacker_key() -> None:
    """A receipt signed by any key other than the pinned one is rejected."""
    real = _runner()
    receipt = real.run_batch([WorklistItem(item_id="enc-9")]).receipts[0]
    assert verify_item_receipt(receipt, public_key=real.public_key) is True
    # No pinned key: refused, even though the receipt embeds a valid key.
    assert verify_item_receipt(receipt) is False

    attacker = _runner()
    forged = attacker.run_batch([WorklistItem(item_id="enc-9")]).receipts[0]
    assert forged.public_key_b64
    assert verify_item_receipt(forged) is False
    assert verify_item_receipt(forged, public_key=real.public_key) is False

    registry = {real.key_id: real.public_key}
    assert verify_item_receipt(receipt, trusted_keys=registry) is True
    assert verify_item_receipt(forged, trusted_keys=registry) is False
    # Relabelling the forged receipt with the trusted key_id breaks its digest.
    relabelled = dataclasses.replace(forged, key_id=real.key_id)
    assert verify_item_receipt(relabelled, trusted_keys=registry) is False
    swapped = dataclasses.replace(receipt, public_key_b64=forged.public_key_b64)
    assert verify_item_receipt(swapped, public_key=real.public_key) is False


def test_runner_requires_injected_signing_key_and_journal_identity_key(
    tmp_path: Path,
) -> None:
    """No ephemeral signing key; a journal needs a persistent identity key."""
    with pytest.raises(ValueError, match="signing_key"):
        WorklistDraftToCommitRunner(
            stage_fn=lambda _item: ItemStageOutcome(staged=True),
            commit_observer=_committed,
            readback_verifier=_good_readback,
        )
    with pytest.raises(ValueError, match="identity_key"):
        _runner(journal_path=tmp_path / "journal.jsonl")


# --- Grok probes: crash, retry and timeout -----------------------------------


@pytest.mark.parametrize("failing", ["commit_observer", "readback_verifier"])
def test_callback_exception_keeps_receipts_and_rerun_skips_committed(
    tmp_path: Path, failing: str
) -> None:
    """An exception on item 2 keeps item 1's receipt, journals both, and a rerun skips item 1."""
    journal = tmp_path / "journal.jsonl"
    key = Ed25519PrivateKey.generate()
    identity_key = b"i" * 32
    staged: list[str] = []
    boom = {"armed": True}

    def stage_fn(item: WorklistItem) -> ItemStageOutcome:
        staged.append(item.item_id)
        return ItemStageOutcome(staged=True)

    def commit_observer(item: WorklistItem) -> CommitObservation:
        if failing == "commit_observer" and item.item_id == "w-2" and boom["armed"]:
            raise RuntimeError("Jane Doe MRN 123 lookup failed")
        return _committed(item)

    def readback_verifier(item: WorklistItem) -> ReadbackVerification:
        if failing == "readback_verifier" and item.item_id == "w-2" and boom["armed"]:
            raise RuntimeError("Jane Doe MRN 123 lookup failed")
        return _good_readback(item)

    def make() -> WorklistDraftToCommitRunner:
        return _runner(
            stage_fn=stage_fn,
            commit_observer=commit_observer,
            readback_verifier=readback_verifier,
            signing_key=key,
            identity_key=identity_key,
            journal_path=journal,
        )

    items = [WorklistItem(item_id=f"w-{n}") for n in (1, 2, 3)]
    first = make()
    result = first.run_batch(items)
    assert staged == ["w-1", "w-2"]
    assert result.verified == 1
    assert result.receipts[0].status is ItemStatus.VERIFIED_COMMITTED
    assert result.receipts[1].status is ItemStatus.RECONCILIATION_REQUIRED
    assert result.receipts[1].reason == f"{failing}_error:RuntimeError"
    assert result.unprocessed_item_refs == (first.item_ref("w-3"),)
    journal_text = journal.read_text(encoding="utf-8")
    assert "Jane Doe" not in journal_text
    assert "w-1" not in journal_text
    entries = [json.loads(line) for line in journal_text.splitlines()]
    assert [e["status"] for e in entries] == [
        "awaiting_human_commit",
        "verified_committed",
        "awaiting_human_commit",
        "reconciliation_required",
    ]

    # A fresh process with the same keys replays item 1 and stops at item 2.
    boom["armed"] = False
    second = make()
    rerun = second.run_batch(items)
    assert staged == ["w-1", "w-2"]
    assert rerun.replayed_item_refs == (second.item_ref("w-1"),)
    assert rerun.receipts[0] == result.receipts[0]
    assert verify_item_receipt(rerun.receipts[0], public_key=key.public_key())
    assert rerun.receipts[1].status is ItemStatus.RECONCILIATION_REQUIRED
    assert rerun.receipts[1].reason.startswith("journal_unresolved_prior_outcome")
    assert rerun.batch_halted is True

    # After the operator confirms item 2 was not written, it may be staged again.
    second.release_reconciliation("w-2", note="checked in SoR")
    third = make()
    final = third.run_batch(items)
    assert staged == ["w-1", "w-2", "w-2", "w-3"]
    assert final.verified == 3
    with pytest.raises(ValueError):
        third.release_reconciliation("w-1")


def test_crash_while_awaiting_commit_blocks_restaging(tmp_path: Path) -> None:
    """A process that dies while awaiting a commit leaves the item unresolved."""
    journal = tmp_path / "journal.jsonl"
    key = Ed25519PrivateKey.generate()

    def dying_observer(_item: WorklistItem) -> CommitObservation:
        raise KeyboardInterrupt

    crashing = _runner(
        commit_observer=dying_observer,
        signing_key=key,
        identity_key=b"j" * 32,
        journal_path=journal,
    )
    with pytest.raises(KeyboardInterrupt):
        crashing.run_batch([WorklistItem(item_id="c-1")])

    staged: list[str] = []
    resumed = _runner(
        stage_fn=lambda item: (
            staged.append(item.item_id) or ItemStageOutcome(staged=True)
        ),
        signing_key=key,
        identity_key=b"j" * 32,
        journal_path=journal,
    )
    assert resumed.journal_status("c-1") is ItemStatus.AWAITING_HUMAN_COMMIT
    result = resumed.run_batch([WorklistItem(item_id="c-1")])
    assert staged == []
    assert result.receipts[0].status is ItemStatus.RECONCILIATION_REQUIRED

    with pytest.raises(ValueError, match="identity_key"):
        _runner(signing_key=key, identity_key=b"x" * 32, journal_path=journal)


# --- Grok probes: draft-only proxy -------------------------------------------


@pytest.mark.parametrize(
    "label",
    [
        "Accept",
        "Save",
        "Send",
        "OK",
        "Approve",
        "Sign&Close",
        "Complete",
        "Signature",
        "e-signature",
        "SignAndClose",
        "approve_and_sign",
        "Save and Sign",
    ],
)
def test_commit_like_labels_are_refused(label: str) -> None:
    """Every commit-like label is refused as a whole word."""
    proxy = DraftOnlyBackendProxy(_FakeDOMBackend())
    with pytest.raises(CommitActionRefusedError):
        proxy.click_button(label)
    assert is_forbidden_commit_action(label) is True


@pytest.mark.parametrize(
    "label",
    ["Save Draft", "Save as Draft", "Assignment of Benefits", "Signal Strength"],
)
def test_draft_labels_remain_allowed(label: str) -> None:
    assert is_forbidden_commit_action(label) is False


def test_proxy_blocks_submit_keys_newlines_unknown_clicks_and_raw_backend() -> None:
    """Enter, newlines, unlisted clicks, unknown methods and the raw backend are refused."""
    dom = _FakeDOMBackend()
    proxy = DraftOnlyBackendProxy(dom)
    for key in ("Enter", "Return", "enter", "ctrl+Enter", "KP_Enter", "\n", "Space"):
        with pytest.raises(CommitActionRefusedError):
            proxy.press(key)
    with pytest.raises(CommitActionRefusedError):
        proxy.press("F9")
    with pytest.raises(CommitActionRefusedError):
        proxy.type_text("x\n")
    with pytest.raises(CommitActionRefusedError):
        proxy.type_text("x\r")
    with pytest.raises(CommitActionRefusedError):
        proxy.click(10, 10)
    with pytest.raises(CommitActionRefusedError):
        proxy.save()
    with pytest.raises(CommitActionRefusedError):
        proxy.run_script("document.forms[0].submit()")
    with pytest.raises(AttributeError):
        _ = proxy._backend
    with pytest.raises(AttributeError):
        proxy.extra = 1
    assert dom.actions == []

    proxy.press("Tab")
    proxy.type_text("Amoxicillin 500mg")
    assert proxy.current_url == dom.current_url
    assert dom.actions == [("press", "Tab"), ("type_text", "Amoxicillin 500mg")]

    advisory = DraftOnlyBackendProxy(dom, allow_unlisted_clicks=True)
    advisory.click(10, 10)
    assert ("click", (10, 10, False)) in dom.actions


def test_stage_fn_receives_the_guarded_proxy() -> None:
    """stage_fn(item, guarded) gets the draft-only proxy, not the raw backend."""
    dom = _FakeDOMBackend()
    received: list[Any] = []

    def stage_fn(item: WorklistItem, guarded: Any) -> ItemStageOutcome:
        received.append(guarded)
        guarded.press("Enter")
        return ItemStageOutcome(staged=True)

    runner = _runner(stage_fn=stage_fn, backend=dom)
    result = runner.run_batch([WorklistItem(item_id="g-1")])
    assert isinstance(received[0], DraftOnlyBackendProxy)
    assert received[0] is not dom
    assert dom.actions == []
    assert result.receipts[0].status is ItemStatus.HALTED
    assert "draft_only_commit_refused" in result.receipts[0].reason


# --- Grok probe: zero-PHI cohort summary --------------------------------------


def test_cohort_summary_uses_keyed_refs_not_raw_item_ids() -> None:
    """MRN-like item ids never appear in the cohort export, receipts or batch id."""
    mrns = ["MRN-0001", "MRN-0002"]
    runner_a = _runner(identity_key=b"a" * 32)
    runner_b = _runner(identity_key=b"b" * 32)
    result = runner_a.run_batch([WorklistItem(item_id=m) for m in mrns])
    exported = json.dumps(result.to_cohort_worklist_dict())
    receipts = json.dumps([r.to_dict() for r in result.receipts])
    for mrn in mrns:
        assert mrn not in exported
        assert mrn not in receipts
        assert mrn not in result.batch_id
        # Not an unsalted SHA-256 a dictionary attack could reverse.
        assert hashlib.sha256(mrn.encode()).hexdigest() not in exported + receipts
    assert runner_a.item_ref(mrns[0]) != runner_b.item_ref(mrns[0])
