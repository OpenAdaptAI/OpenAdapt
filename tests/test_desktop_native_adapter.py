"""Tests for VerifiedDesktopRecordAdapter, ActionRiskClassifier, and VerifiedUndoStack."""

from __future__ import annotations

from pathlib import Path

import pytest

from openadapt.desktop_native_adapter import (
    ActionRiskClass,
    ActionRiskClassifier,
    CannotUndoError,
    DesktopControl,
    DesktopWindowInfo,
    VerifiedDesktopRecordAdapter,
)
from openadapt.wrap_sdk import WrapBlockedError


class _FakeDesktopSurface:
    """In-memory cross-platform NativeDesktopSurface simulating a Windows UIA / macOS AX desktop app."""

    def __init__(self) -> None:
        self.window = DesktopWindowInfo(
            window_id="hwnd_1001",
            title="Desktop Clinical Workspace — SYNTHETIC, ALICE",
            process_name="clinical_desktop.exe",
            bounds=(0, 0, 1920, 1080),
        )
        self.controls: dict[str, DesktopControl] = {
            "banner": DesktopControl(
                control_id="banner",
                control_type="Text",
                name="Patient Banner",
                automation_id="patient_banner",
                value="PT-101 | ENC-9001 | SYNTHETIC, ALICE | 1962-05-10",
                bounds=(20, 10, 600, 32),
            ),
            "note": DesktopControl(
                control_id="note",
                control_type="Document",
                name="Progress Note",
                automation_id="note_editor",
                value="Assessment: Paroxysmal atrial fibrillation, stable on apixaban.",
                bounds=(20, 60, 800, 300),
            ),
            "addendum": DesktopControl(
                control_id="addendum",
                control_type="Edit",
                name="Addendum",
                automation_id="addendum_box",
                value="Clinician initial note.",
                bounds=(20, 380, 800, 140),
            ),
            "icd10": DesktopControl(
                control_id="icd10",
                control_type="Edit",
                name="Diagnoses",
                automation_id="icd10_box",
                value="I48.0",
                bounds=(20, 540, 400, 36),
            ),
            "save_draft": DesktopControl(
                control_id="save_draft",
                control_type="Button",
                name="Save Draft",
                automation_id="btn_save_draft",
                bounds=(20, 600, 140, 40),
            ),
            "sign_note": DesktopControl(
                control_id="sign_note",
                control_type="Button",
                name="Sign Note",
                automation_id="btn_sign_note",
                bounds=(180, 600, 140, 40),
            ),
            "delete_note": DesktopControl(
                control_id="delete_note",
                control_type="Button",
                name="Delete Draft",
                automation_id="btn_delete",
                bounds=(340, 600, 140, 40),
            ),
        }
        self.values: dict[str, str] = {k: c.value for k, c in self.controls.items()}
        self.clicked: list[str] = []

    def get_foreground_window(self) -> DesktopWindowInfo:
        return self.window

    def list_controls(
        self, *, max_elements: int = 200, time_budget_ms: float = 150.0
    ) -> list[DesktopControl]:
        out: list[DesktopControl] = []
        for cid, c in self.controls.items():
            out.append(
                DesktopControl(
                    control_id=c.control_id,
                    control_type=c.control_type,
                    name=c.name,
                    automation_id=c.automation_id,
                    value=self.values[cid],
                    bounds=c.bounds,
                    enabled=c.enabled,
                    visible=c.visible,
                    is_password=c.is_password,
                )
            )
        return out[:max_elements]

    def read_control_text(self, control_id: str) -> str:
        return self.values[control_id]

    def write_control_text(self, control_id: str, text: str) -> None:
        self.values[control_id] = text

    def click_control(self, control_id: str) -> None:
        self.clicked.append(control_id)


def test_action_risk_classifier_blocks_attestation_and_destructive_controls() -> None:
    for label in ("Sign Note", "Sign Orders", "Close Visit", "Submit Charge", "Cosign"):
        a = ActionRiskClassifier.classify(label)
        assert a.risk_class == ActionRiskClass.NEVER_AUTO_ATTESTATION
        assert a.allow_auto_click is False

    for label in ("Delete Draft", "Discard Changes", "Pay Now", "Void Order"):
        a = ActionRiskClassifier.classify(label)
        assert a.risk_class == ActionRiskClass.IRREVERSIBLE_DESTRUCTIVE
        assert a.allow_auto_click is False

    draft = ActionRiskClassifier.classify("Save Draft")
    assert draft.risk_class == ActionRiskClass.SAFE_DRAFT
    assert draft.allow_auto_click is True


def test_desktop_read_record_zero_vlm_and_explicit_unchecked_fields(
    tmp_path: Path,
) -> None:
    surface = _FakeDesktopSurface()
    adapter = VerifiedDesktopRecordAdapter(
        surface=surface, ledger_path=tmp_path / "desktop.sqlite3"
    )

    snap = adapter.read_record(
        identity_matcher={"automation_id": "patient_banner"},
        field_matchers={
            "note": {"automation_id": "note_editor"},
            "labs": {"automation_id": "labs_panel"},  # not open on screen
            "imaging": {"automation_id": "imaging_panel"},  # not open on screen
        },
    )
    assert snap.vlm_called is False
    assert snap.record_identity == "PT-101 | ENC-9001 | SYNTHETIC, ALICE | 1962-05-10"
    assert "atrial fibrillation" in snap.fields["note"]
    assert set(snap.unchecked_fields) == {"labs", "imaging"}


def test_desktop_write_blocks_sign_note_and_supports_guide_only(tmp_path: Path) -> None:
    surface = _FakeDesktopSurface()
    adapter = VerifiedDesktopRecordAdapter(
        surface=surface, ledger_path=tmp_path / "desktop.sqlite3"
    )
    rec_id = surface.values["banner"]

    # 1. Attempting to click "Sign Note" is ALWAYS blocked at the executor layer
    blocked = adapter.write_record(
        expected_window_id="hwnd_1001",
        expected_record_identity=rec_id,
        identity_matcher={"automation_id": "patient_banner"},
        field_updates=[
            ("addendum", {"automation_id": "addendum_box"}, "Suggested A/P")
        ],
        save_button_matcher={"automation_id": "btn_sign_note"},
        approval_cb=lambda _: True,
    )
    assert blocked.status == "blocked_risk"
    assert surface.clicked == []
    assert surface.values["addendum"] == "Clinician initial note."

    # 2. Guide-only mode returns bounding boxes with ZERO mutation
    guide = adapter.write_record(
        expected_window_id="hwnd_1001",
        expected_record_identity=rec_id,
        identity_matcher={"automation_id": "patient_banner"},
        field_updates=[
            ("addendum", {"automation_id": "addendum_box"}, "Suggested A/P")
        ],
        save_button_matcher={"automation_id": "btn_save_draft"},
        guide_only=True,
    )
    assert guide.status == "guide_only"
    assert len(guide.guide_callouts) == 2
    assert surface.clicked == []
    assert surface.values["addendum"] == "Clinician initial note."


def test_desktop_write_non_destructive_toctou_and_verified_undo(tmp_path: Path) -> None:
    surface = _FakeDesktopSurface()
    adapter = VerifiedDesktopRecordAdapter(
        surface=surface, ledger_path=tmp_path / "desktop.sqlite3"
    )
    rec_id = surface.values["banner"]

    # 1. overwrite_if_empty refuses when clinician text already exists
    refused = adapter.write_record(
        expected_window_id="hwnd_1001",
        expected_record_identity=rec_id,
        identity_matcher={"automation_id": "patient_banner"},
        field_updates=[("addendum", {"automation_id": "addendum_box"}, "New text")],
        save_button_matcher={"automation_id": "btn_save_draft"},
        merge_mode="overwrite_if_empty",
        approval_cb=lambda _: True,
    )
    assert refused.status == "blocked_existing_content"

    # 2. TOCTOU: if patient switches during human approval wait, write is blocked!
    def _approve_while_chart_switches(_proposal: dict) -> bool:
        surface.values["banner"] = "PT-999 | ENC-9999 | OTHER, PATIENT | 1970-01-01"
        return True

    drifted = adapter.write_record(
        expected_window_id="hwnd_1001",
        expected_record_identity=rec_id,
        identity_matcher={"automation_id": "patient_banner"},
        field_updates=[
            ("addendum", {"automation_id": "addendum_box"}, "Should not land")
        ],
        save_button_matcher={"automation_id": "btn_save_draft"},
        approval_cb=_approve_while_chart_switches,
    )
    assert drifted.status == "blocked_identity_drift"
    assert surface.values["addendum"] == "Clinician initial note."
    assert surface.clicked == []

    # Restore original chart
    surface.values["banner"] = rec_id

    # 3. Default merge_mode="append" preserves clinician text, saves draft, signs Ed25519 receipt
    ok = adapter.write_record(
        expected_window_id="hwnd_1001",
        expected_record_identity=rec_id,
        identity_matcher={"automation_id": "patient_banner"},
        field_updates=[
            ("addendum", {"automation_id": "addendum_box"}, "Added MDM justification.")
        ],
        save_button_matcher={"automation_id": "btn_save_draft"},
        approval_cb=lambda _: True,
    )
    assert ok.status == "confirmed"
    assert ok.ed25519_verified is True
    assert (
        surface.values["addendum"]
        == "Clinician initial note.\n\nAdded MDM justification."
    )
    assert surface.clicked == ["save_draft"]
    assert len(adapter.undo_stack) == 1

    # 4. State-verified undo refuses if clinician manually edited the field afterward
    surface.values["addendum"] += " [clinician manual edit]"
    with pytest.raises(CannotUndoError):
        adapter.undo_stack.undo_last(surface)

    # Restore to exact automated post-state -> undo succeeds and restores exact pre-state!
    surface.values["addendum"] = "Clinician initial note.\n\nAdded MDM justification."
    undone = adapter.undo_stack.undo_last(surface)
    assert undone.before_text == "Clinician initial note."
    assert surface.values["addendum"] == "Clinician initial note."


def test_ambiguous_desktop_control_fails_closed(tmp_path: Path) -> None:
    surface = _FakeDesktopSurface()
    # Add a second identical "Save Draft" button (e.g. sibling pane)
    surface.controls["save_draft_2"] = DesktopControl(
        control_id="save_draft_2",
        control_type="Button",
        name="Save Draft",
        automation_id="btn_save_draft_2",
        bounds=(500, 600, 140, 40),
    )
    surface.values["save_draft_2"] = ""
    adapter = VerifiedDesktopRecordAdapter(
        surface=surface, ledger_path=tmp_path / "desktop.sqlite3"
    )
    with pytest.raises(WrapBlockedError):
        adapter.write_record(
            expected_window_id="hwnd_1001",
            expected_record_identity=surface.values["banner"],
            identity_matcher={"automation_id": "patient_banner"},
            field_updates=[("addendum", {"automation_id": "addendum_box"}, "Text")],
            save_button_matcher={"name_contains": "Save Draft"},
            approval_cb=lambda _: True,
        )
