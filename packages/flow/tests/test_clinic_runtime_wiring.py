"""Integration tests wiring clinical_modals, pagination, typeahead, and local trust into runtime."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openadapt_flow.clinical_modals import (
    ModalCategory,
    ModalDisposition,
    ModalSnapshot,
)
from openadapt_flow.deployment import DeploymentConfig, EffectsConfig, PolicySection
from openadapt_flow.ir import (
    ActionKind,
    Anchor,
    Postcondition,
    PostconditionKind,
    Step,
    Workflow,
)
from openadapt_flow.local_trust import (
    DEFAULT_LOCAL_QUALIFICATION_FILENAME,
    LOCAL_QUALIFICATION_SCHEMA,
    TRUST_METADATA_FILENAME,
    TRUST_METADATA_SCHEMA,
    TRUST_PRIVATE_KEY_FILENAME,
    TRUST_PUBLIC_KEY_FILENAME,
    sign_local_qualification_certificate,
)
from openadapt_flow.pagination import PageSnapshot, PaginationStatus
from openadapt_flow.run_gate import (
    GATE_LOCAL_QUALIFICATION,
    evaluate_run_gate,
)
from openadapt_flow.runtime.clinic_hooks import (
    ClinicHooksConfig,
    PaginationHookConfig,
    TypeAheadHookConfig,
    check_clinical_modal_on_frame,
    resolve_paginated_target,
    select_typeahead_value,
)
from openadapt_flow.runtime.effects import Effect, EffectKind
from openadapt_flow.runtime.replayer import Replayer
from openadapt_flow.typeahead import DisambiguationStatus, TypeAheadCandidate

_BUNDLE_KEY = "correct horse battery staple"
_PC = [Postcondition(kind=PostconditionKind.TEXT_PRESENT, text="Saved OK")]


def _make_png(width: int = 400, height: int = 300, *, shade: int = 240) -> bytes:
    """Create minimal valid RGB PNG bytes using stdlib only."""
    row = bytes([0]) + bytes([shade, shade, shade]) * width
    raw = row * height

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )


_FAKE_PNG_1 = _make_png(shade=240)
_FAKE_PNG_2 = _make_png(shade=220)


class _FakeVision:
    """Minimal vision stand-in that needs no OCR/image dependencies."""

    def __init__(
        self,
        *,
        text_positions_by_frame: Optional[
            dict[bytes, dict[str, tuple[int, int]]]
        ] = None,
        ocr_by_frame: Optional[dict[bytes, str]] = None,
    ) -> None:
        self._positions = text_positions_by_frame or {}
        self._ocr = ocr_by_frame or {}

    def wait_settled(self, backend: Any, **_kwargs: Any) -> bytes:
        return backend.screenshot()

    def find_template(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def find_text(
        self,
        png: bytes,
        text: str,
        *,
        region: Any = None,
        raise_on_ambiguity: bool = False,
        **_kwargs: Any,
    ) -> Optional[Any]:
        del region, raise_on_ambiguity
        frame_map = self._positions.get(png, {})
        if text in frame_map:
            x, y = frame_map[text]
            return SimpleNamespace(
                point=(x, y),
                confidence=0.99,
                region=(max(0, x - 20), max(0, y - 10), 40, 20),
            )
        return None

    def text_present(self, png: bytes, text: str, **_kwargs: Any) -> bool:
        if text in self._positions.get(png, {}):
            return True
        return text.casefold() in self._ocr.get(png, "").casefold()

    def ocr(self, png: bytes, **_kwargs: Any) -> str:
        return self._ocr.get(png, "")

    def phash_png(self, png: bytes) -> str:
        return hashlib.sha256(png).hexdigest()[:16]

    def phash_distance(self, a: str, b: str) -> int:
        return 0 if a == b else 16


class _FakeClinicBackend:
    """Fake backend supporting clinical modals, pagination, and typeahead."""

    def __init__(
        self,
        *,
        frames: Optional[list[bytes]] = None,
        pages: Optional[list[PageSnapshot]] = None,
        modal: Any = None,
        candidates_sequence: Optional[list[list[TypeAheadCandidate]]] = None,
        readback_override: Optional[str] = None,
        stuck_pagination: bool = False,
    ) -> None:
        self._frames = frames or [_FAKE_PNG_1]
        self._pages = pages or []
        self._page_idx = 0
        self._modal = modal
        self._candidates_seq = candidates_sequence or []
        self._cand_poll = 0
        self._readback_override = readback_override
        self._stuck_pagination = stuck_pagination

        self.clicks: list[tuple[int, int]] = []
        self.typed: list[str] = []
        self.pressed: list[str] = []
        self.dismissed_modals: list[str] = []
        self.selected_candidates: list[TypeAheadCandidate] = []
        self.focused_value: Optional[str] = None

    def screenshot(self) -> bytes:
        idx = min(self._page_idx, len(self._frames) - 1)
        return self._frames[idx]

    def click(self, x: int, y: int, *, double: bool = False) -> None:
        del double
        self.clicks.append((int(x), int(y)))

    def double_click(self, x: int, y: int) -> None:
        self.clicks.append((int(x), int(y)))

    def type_text(self, text: str) -> None:
        self.typed.append(text)
        self.focused_value = text

    def press(self, key: str) -> None:
        self.pressed.append(key)

    def read_modal(self) -> Any:
        return self._modal

    def dismiss_modal(self, button: str) -> None:
        self.dismissed_modals.append(button)
        self._modal = None

    def read_table_page(self) -> Optional[PageSnapshot]:
        if not self._pages:
            return None
        if self._page_idx >= len(self._pages):
            return None
        return self._pages[self._page_idx]

    def next_page(self) -> bool:
        if self._stuck_pagination:
            return True
        if self._page_idx + 1 < len(self._pages):
            self._page_idx += 1
            return True
        return False

    def read_typeahead_candidates(self) -> list[TypeAheadCandidate]:
        if not self._candidates_seq:
            return []
        idx = min(self._cand_poll, len(self._candidates_seq) - 1)
        self._cand_poll += 1
        return list(self._candidates_seq[idx])

    def select_typeahead_candidate(self, cand: TypeAheadCandidate) -> None:
        self.selected_candidates.append(cand)
        self.focused_value = (
            self._readback_override
            if self._readback_override is not None
            else cand.label
        )

    def read_typeahead_value(self) -> Optional[str]:
        return self.focused_value


# ---------------------------------------------------------------------------
# 1. Clinical modals wired into Replayer
# ---------------------------------------------------------------------------


class TestClinicalModalRuntimeWiring:
    @pytest.mark.parametrize(
        "alert_text",
        [
            "Allergy Alert: Severe penicillin allergy detected. Override or Cancel?",
            "Drug Interaction Warning: Warfarin and Aspirin interaction.",
            "Duplicate Order: Amoxicillin 500mg already ordered today.",
            "Wrong Patient Warning: Patient mismatch between chart and order.",
        ],
    )
    def test_clinical_safety_alerts_always_halt_never_dismiss(
        self, alert_text: str
    ) -> None:
        outcome = check_clinical_modal_on_frame(
            alert_text,
            allow_dismiss_benign=True,
        )
        assert outcome.modal_detected is True
        assert outcome.should_halt is True
        assert outcome.can_dismiss is False
        assert outcome.dismiss_button is None
        assert outcome.classification is not None
        assert outcome.classification.disposition is ModalDisposition.HALT_FOR_HUMAN

    def test_benign_session_notice_respects_allow_dismiss_flag(self) -> None:
        notice = ModalSnapshot(
            title="Session Timeout",
            body="Your session will expire in 2 minutes due to inactivity.",
            buttons=("Log Out", "Stay Signed In"),
        )
        halted = check_clinical_modal_on_frame(notice, allow_dismiss_benign=False)
        assert halted.modal_detected is True
        assert halted.should_halt is True
        assert halted.can_dismiss is False

        allowed = check_clinical_modal_on_frame(notice, allow_dismiss_benign=True)
        assert allowed.modal_detected is True
        assert allowed.should_halt is False
        assert allowed.can_dismiss is True
        assert allowed.dismiss_button == "Stay Signed In"
        assert allowed.classification is not None
        assert allowed.classification.category is ModalCategory.SESSION_TIMEOUT

    def test_replayer_halts_on_allergy_alert_with_zero_clicks(
        self, tmp_path: Path
    ) -> None:
        backend = _FakeClinicBackend(
            frames=[_FAKE_PNG_1],
            modal=ModalSnapshot(
                title="Drug-Allergy Alert",
                body="Severe penicillin allergy alert. Do you want to proceed?",
                buttons=("Override", "Cancel"),
            ),
        )
        vision = _FakeVision(
            text_positions_by_frame={_FAKE_PNG_1: {"Submit Order": (120, 80)}}
        )
        wf = Workflow(
            name="order-entry",
            steps=[
                Step(
                    id="submit_order",
                    intent="Click Submit Order",
                    action=ActionKind.CLICK,
                    anchor=Anchor(
                        template="submit.png",
                        region=(100, 60, 80, 40),
                        click_point=(120, 80),
                        ocr_text="Submit Order",
                    ),
                )
            ],
        )
        replayer = Replayer(
            backend,
            vision=vision,
            use_structural=False,
            clinic_hooks=ClinicHooksConfig(
                check_clinical_modals=True,
                allow_dismiss_benign_modals=True,
            ),
        )
        report = replayer.run(wf, bundle_dir=tmp_path, run_dir=tmp_path / "run")

        assert report.success is False
        assert len(report.results) == 1
        step_res = report.results[0]
        assert step_res.ok is False
        assert step_res.safety_halt is True
        assert step_res.failure_category == "safety_halt"
        assert "Clinical modal guard halted" in (step_res.error or "")
        # Strict zero wrong clicks and zero auto-dismissals.
        assert backend.clicks == []
        assert backend.dismissed_modals == []

    def test_replayer_dismisses_benign_session_notice_when_opted_in(
        self, tmp_path: Path
    ) -> None:
        backend = _FakeClinicBackend(
            frames=[_FAKE_PNG_1],
            modal=ModalSnapshot(
                title="Session Timeout",
                body="Session expiring due to inactivity.",
                buttons=("Log Out", "Stay Signed In"),
            ),
        )
        vision = _FakeVision(
            text_positions_by_frame={_FAKE_PNG_1: {"Open Chart": (150, 90)}}
        )
        wf = Workflow(
            name="chart-nav",
            steps=[
                Step(
                    id="open_chart",
                    intent="Click Open Chart",
                    action=ActionKind.CLICK,
                    anchor=Anchor(
                        template="open.png",
                        region=(120, 70, 80, 40),
                        click_point=(150, 90),
                        ocr_text="Open Chart",
                    ),
                )
            ],
        )
        replayer = Replayer(
            backend,
            vision=vision,
            use_structural=False,
            clinic_hooks=ClinicHooksConfig(
                check_clinical_modals=True,
                allow_dismiss_benign_modals=True,
            ),
        )
        report = replayer.run(wf, bundle_dir=tmp_path, run_dir=tmp_path / "run")

        assert report.success is True
        assert backend.dismissed_modals == ["Stay Signed In"]
        assert backend.clicks == [(150, 90)]


# ---------------------------------------------------------------------------
# 2. Pagination wired into Replayer
# ---------------------------------------------------------------------------


class TestPaginationRuntimeWiring:
    def test_replayer_traverses_page_1_to_page_2_for_offpage_row(
        self, tmp_path: Path
    ) -> None:
        pages = [
            PageSnapshot(
                rows=[
                    {"mrn": "MRN-101", "patient": "Alice Smith"},
                    {"mrn": "MRN-102", "patient": "Bob Jones"},
                ],
                header_text="1-2 of 4",
                has_next=True,
            ),
            PageSnapshot(
                rows=[
                    {"mrn": "MRN-202", "patient": "Maria Garcia"},
                    {"mrn": "MRN-203", "patient": "Lee Chen"},
                ],
                header_text="3-4 of 4",
                has_next=False,
            ),
        ]
        backend = _FakeClinicBackend(
            frames=[_FAKE_PNG_1, _FAKE_PNG_2],
            pages=pages,
        )
        vision = _FakeVision(
            text_positions_by_frame={
                _FAKE_PNG_1: {"MRN-101": (50, 40), "MRN-102": (50, 80)},
                _FAKE_PNG_2: {"MRN-202": (60, 120), "MRN-203": (60, 160)},
            }
        )
        wf = Workflow(
            name="worklist-click",
            steps=[
                Step(
                    id="select_row",
                    intent="Select off-page patient row MRN-202",
                    action=ActionKind.CLICK,
                    timeout_s=0.1,
                    anchor=Anchor(
                        template="row.png",
                        region=(40, 100, 100, 30),
                        click_point=(60, 120),
                        ocr_text="MRN-202",
                    ),
                )
            ],
        )
        replayer = Replayer(
            backend,
            vision=vision,
            use_structural=False,
            clinic_hooks=ClinicHooksConfig(
                pagination_by_step={
                    "select_row": PaginationHookConfig(
                        key_fields=("mrn",),
                        max_pages=5,
                        target_match={"mrn": "MRN-202"},
                    )
                }
            ),
        )
        report = replayer.run(wf, bundle_dir=tmp_path, run_dir=tmp_path / "run")

        assert report.success is True
        assert backend._page_idx == 1
        assert backend.clicks == [(60, 120)]
        pag_res = replayer._last_pagination_resolution
        assert pag_res.found is True
        assert pag_res.page_index == 1
        assert pag_res.matched_row == {"mrn": "MRN-202", "patient": "Maria Garcia"}

    def test_replayer_halts_on_pagination_cycle_with_zero_clicks(
        self, tmp_path: Path
    ) -> None:
        pages = [
            PageSnapshot(
                rows=[{"mrn": "MRN-101", "patient": "Alice Smith"}],
                header_text="1-1 of 5",
                has_next=True,
            ),
        ]
        backend = _FakeClinicBackend(
            frames=[_FAKE_PNG_1],
            pages=pages,
            stuck_pagination=True,
        )
        vision = _FakeVision(
            text_positions_by_frame={_FAKE_PNG_1: {"MRN-101": (50, 40)}}
        )
        wf = Workflow(
            name="worklist-cycle",
            steps=[
                Step(
                    id="select_row",
                    intent="Find MRN-999",
                    action=ActionKind.CLICK,
                    timeout_s=0.1,
                    anchor=Anchor(
                        template="row.png",
                        region=(40, 100, 100, 30),
                        click_point=(60, 120),
                        ocr_text="MRN-999",
                    ),
                )
            ],
        )
        replayer = Replayer(
            backend,
            vision=vision,
            use_structural=False,
            clinic_hooks=ClinicHooksConfig(
                pagination_by_step={
                    "select_row": PaginationHookConfig(
                        key_fields=("mrn",),
                        max_pages=5,
                        target_match={"mrn": "MRN-999"},
                    )
                }
            ),
        )
        report = replayer.run(wf, bundle_dir=tmp_path, run_dir=tmp_path / "run")

        assert report.success is False
        assert report.results[0].safety_halt is True
        assert "CYCLE_DETECTED" in (report.results[0].error or "")
        assert backend.clicks == []

    def test_replayer_executes_paginate_until_eof_action(self, tmp_path: Path) -> None:
        pages = [
            PageSnapshot(
                rows=[{"mrn": "M1"}, {"mrn": "M2"}],
                header_text="1-2 of 3",
                has_next=True,
            ),
            PageSnapshot(
                rows=[{"mrn": "M2"}, {"mrn": "M3"}],
                header_text="2-3 of 3",
                has_next=False,
            ),
        ]
        backend = _FakeClinicBackend(frames=[_FAKE_PNG_1, _FAKE_PNG_2], pages=pages)
        wf = Workflow(
            name="eof-extract",
            steps=[
                Step(
                    id="walk_all",
                    intent="Paginate all rows",
                    action=ActionKind.PAGINATE_UNTIL_EOF,
                )
            ],
        )
        replayer = Replayer(
            backend,
            vision=_FakeVision(),
            use_structural=False,
            clinic_hooks=ClinicHooksConfig(
                pagination_by_step={
                    "walk_all": PaginationHookConfig(key_fields=("mrn",), max_pages=5)
                }
            ),
        )
        report = replayer.run(wf, bundle_dir=tmp_path, run_dir=tmp_path / "run")

        assert report.success is True
        pag_res = replayer._last_pagination_resolution
        assert pag_res.status is PaginationStatus.COMPLETE
        assert [r["mrn"] for r in pag_res.pagination.rows] == ["M1", "M2", "M3"]

    def test_resolve_paginated_target_enforces_max_pages_bound(self) -> None:
        step = Step(id="s", intent="Find M99", action=ActionKind.CLICK)
        res = resolve_paginated_target(
            backend=object(),
            step=step,
            key_fields=("mrn",),
            max_pages=2,
            target_match={"mrn": "M99"},
            fetch_page=lambda idx: PageSnapshot(
                rows=[{"mrn": f"M{idx}"}], has_next=True
            ),
        )
        assert res.found is False
        assert res.status is PaginationStatus.MAX_PAGES_EXCEEDED


# ---------------------------------------------------------------------------
# 3. Typeahead wired into Replayer
# ---------------------------------------------------------------------------


class TestTypeaheadRuntimeWiring:
    def test_replayer_selects_canonical_typeahead_and_verifies_readback(
        self, tmp_path: Path
    ) -> None:
        c1 = TypeAheadCandidate(
            label="Maria Garcia (04/12/1980)",
            fields={"name": "Maria Garcia", "dob": "04/12/1980", "mrn": "MRN-101"},
            candidate_id="c1",
            index=0,
        )
        c2 = TypeAheadCandidate(
            label="Maria Garcia (09/03/1975)",
            fields={"name": "Maria Garcia", "dob": "09/03/1975", "mrn": "MRN-202"},
            candidate_id="c2",
            index=1,
        )
        backend = _FakeClinicBackend(
            frames=[_FAKE_PNG_1],
            candidates_sequence=[[], [c1, c2], [c1, c2]],
        )
        vision = _FakeVision(
            text_positions_by_frame={_FAKE_PNG_1: {"Patient": (200, 100)}}
        )
        wf = Workflow(
            name="patient-picker",
            steps=[
                Step(
                    id="pick_patient",
                    intent="Select patient from typeahead",
                    action=ActionKind.SELECT_OPTION,
                    param="patient_name",
                    selection_commit_key="Enter",
                    selection_region=(160, 85, 160, 30),
                    anchor=Anchor(
                        template="picker.png",
                        region=(160, 85, 160, 30),
                        click_point=(200, 100),
                        ocr_text="Patient",
                    ),
                )
            ],
        )
        replayer = Replayer(
            backend,
            vision=vision,
            use_structural=False,
            clinic_hooks=ClinicHooksConfig(
                typeahead_by_step={
                    "pick_patient": TypeAheadHookConfig(
                        primary_key="name",
                        secondary_keys={"dob": "1980-04-12"},
                        timeout_s=1.0,
                        poll_interval_s=0.005,
                        settle_polls=2,
                    )
                }
            ),
        )
        report = replayer.run(
            wf,
            params={"patient_name": "Maria Garcia"},
            bundle_dir=tmp_path,
            run_dir=tmp_path / "run",
        )

        assert report.success is True
        assert report.results[0].input_verified is True
        assert backend.typed == ["Maria Garcia"]
        assert [c.candidate_id for c in backend.selected_candidates] == ["c1"]
        assert backend.focused_value == "Maria Garcia (04/12/1980)"

    def test_replayer_halts_on_typeahead_readback_mismatch(
        self, tmp_path: Path
    ) -> None:
        c1 = TypeAheadCandidate(
            label="Maria Garcia (04/12/1980)",
            fields={"name": "Maria Garcia", "dob": "04/12/1980"},
            candidate_id="c1",
        )
        backend = _FakeClinicBackend(
            frames=[_FAKE_PNG_1],
            candidates_sequence=[[c1], [c1]],
            readback_override="Wrong Patient (01/01/1970)",
        )
        wf = Workflow(
            name="patient-picker-mismatch",
            steps=[
                Step(
                    id="pick_patient",
                    intent="Select patient",
                    action=ActionKind.TYPE,
                    text="Maria Garcia",
                )
            ],
        )
        replayer = Replayer(
            backend,
            vision=_FakeVision(),
            use_structural=False,
            clinic_hooks=ClinicHooksConfig(
                typeahead_by_step={
                    "pick_patient": TypeAheadHookConfig(
                        primary_key="name",
                        secondary_keys={"dob": "1980-04-12"},
                        timeout_s=1.0,
                        poll_interval_s=0.005,
                        settle_polls=2,
                    )
                }
            ),
        )
        report = replayer.run(wf, bundle_dir=tmp_path, run_dir=tmp_path / "run")

        assert report.success is False
        assert report.results[0].safety_halt is True
        assert report.results[0].input_verified is False
        assert "read-back mismatch" in (report.results[0].error or "")

    def test_select_typeahead_value_halts_on_ambiguous_tie(self) -> None:
        dup1 = TypeAheadCandidate(
            label="John Smith",
            fields={"name": "John Smith", "dob": "1980-01-01"},
            candidate_id="d1",
        )
        dup2 = TypeAheadCandidate(
            label="John Smith",
            fields={"name": "John Smith", "dob": "01/01/1980"},
            candidate_id="d2",
        )
        backend = _FakeClinicBackend(candidates_sequence=[[dup1, dup2], [dup1, dup2]])
        step = Step(id="s1", intent="Pick patient", action=ActionKind.TYPE)
        res = select_typeahead_value(
            backend,
            step,
            "John Smith",
            primary_key="name",
            secondary_keys={"dob": "1980-01-01"},
            timeout_s=1.0,
            poll_interval_s=0.005,
            settle_polls=2,
        )
        assert res.ok is False
        assert res.status is DisambiguationStatus.HALT_AMBIGUOUS_TIE
        assert backend.selected_candidates == []


# ---------------------------------------------------------------------------
# 4. run_gate.py enforcement of trust_init + openadapt.local-qualification/v1
# ---------------------------------------------------------------------------


def _init_trust_dir(trust_dir: Path, *, owner: str = "clinic-ops") -> Ed25519PrivateKey:
    """Create a trust directory matching ``openadapt.trust_init`` on-disk schema."""
    trust_dir.mkdir(parents=True, exist_ok=True)
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key()
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    raw_pub = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    fingerprint = hashlib.sha256(raw_pub).hexdigest()
    key_id = f"ed25519:{fingerprint[:16]}"
    pub_b64 = base64.b64encode(raw_pub).decode("ascii")

    priv_path = trust_dir / TRUST_PRIVATE_KEY_FILENAME
    pub_path = trust_dir / TRUST_PUBLIC_KEY_FILENAME
    meta_path = trust_dir / TRUST_METADATA_FILENAME
    priv_path.write_bytes(priv_pem)
    if os.name == "posix":
        os.chmod(priv_path, 0o600)
    pub_path.write_bytes(pub_pem)
    meta_path.write_text(
        json.dumps(
            {
                "schema": TRUST_METADATA_SCHEMA,
                "key_id": key_id,
                "fingerprint_sha256": fingerprint,
                "algorithm": "Ed25519",
                "storage_backend": "file",
                "key_dir": str(trust_dir),
                "metadata_path": str(meta_path),
                "public_key_path": str(pub_path),
                "private_key_path": str(priv_path),
                "public_key_pem": pub_pem.decode("utf-8"),
                "public_key_b64": pub_b64,
                "created_at": "2026-11-29T00:00:00Z",
                "owner": owner,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return private_key


def _build_sealed_clinical_bundle(
    tmp_path: Path, name: str = "clinic-intake"
) -> tuple[Workflow, Path]:
    wf = Workflow(
        name=name,
        steps=[
            Step(
                id="s0",
                intent="Open patient chart",
                action=ActionKind.CLICK,
                risk="reversible",
                anchor=Anchor(
                    template="s0.png",
                    region=(0, 0, 10, 10),
                    click_point=(5, 5),
                    ocr_text="Open",
                    context_text="Row 42 Jane Doe",
                ),
                identity_armed=True,
                expect=list(_PC),
            ),
            Step(
                id="s1",
                intent="Save intake note",
                action=ActionKind.CLICK,
                risk="irreversible",
                anchor=Anchor(
                    template="s1.png",
                    region=(0, 0, 10, 10),
                    click_point=(5, 5),
                    ocr_text="Save",
                    context_text="Row 42 Jane Doe",
                ),
                identity_armed=True,
                effects=[
                    Effect(
                        kind=EffectKind.RECORD_WRITTEN,
                        match={"patient_id": "p1"},
                        idempotency_key="run-1",
                        risk="irreversible",
                    )
                ],
                expect=list(_PC),
            ),
        ],
    )
    bundle_dir = tmp_path / name
    wf.save(bundle_dir, encrypt=True, key=_BUNDLE_KEY)
    loaded = Workflow.load(bundle_dir, key=_BUNDLE_KEY)
    return loaded, bundle_dir


def _local_qual_payload(bundle_dir: Path) -> dict[str, Any]:
    return {
        "schema": LOCAL_QUALIFICATION_SCHEMA,
        "qualified": True,
        "target": str(bundle_dir),
        "save_mode": "autosave",
        "requires_save_button": False,
        "persisted_fields_verified": ["status_code", "effective_date"],
        "unverified_fields": [],
        "checks": [
            {
                "name": "save_mode_contract",
                "passed": True,
                "detail": "Mode 'autosave' enabled.",
            },
            {
                "name": "persisted_state_readback",
                "passed": True,
                "detail": "Verified persisted readback for 2 field(s).",
            },
        ],
        "generated_at": "2026-11-29T10:00:00Z",
    }


def _clinical_deployment() -> DeploymentConfig:
    return DeploymentConfig(
        effects=EffectsConfig(
            kind="rest", records_path="/api/db", base_url="http://sor.local"
        ),
        policy=PolicySection(policy="clinical-write"),
    )


class TestRunGateLocalTrustAndQualification:
    def test_accepts_valid_signed_local_qualification_cert(
        self, tmp_path: Path
    ) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        _init_trust_dir(trust_dir)
        now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

        assert wf.manifest is not None
        cert = sign_local_qualification_certificate(
            _local_qual_payload(bundle_dir),
            trust_dir=trust_dir,
            workflow_name=wf.name,
            bundle_content_digest=wf.manifest.content_digest,
            now=now,
            valid_for_seconds=86400 * 7,
        )
        cert_path = tmp_path / "local_qual.json"
        cert_path.write_text(json.dumps(cert, indent=2), encoding="utf-8")

        report = evaluate_run_gate(
            wf,
            bundle_dir=bundle_dir,
            deployment=_clinical_deployment(),
            effect_verifier=object(),
            trust_dir=trust_dir,
            local_qualification_cert=cert_path,
            require_local_qualification=True,
            now=now + timedelta(hours=1),
        )
        assert report.passed, report.render()
        gate = report.gate(GATE_LOCAL_QUALIFICATION)
        assert gate is not None
        assert gate.passed is True
        assert LOCAL_QUALIFICATION_SCHEMA in gate.detail

    def test_refuses_expired_local_qualification_cert(self, tmp_path: Path) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        _init_trust_dir(trust_dir)
        issued = datetime(2026, 11, 1, 10, 0, 0, tzinfo=timezone.utc)

        assert wf.manifest is not None
        payload = _local_qual_payload(bundle_dir)
        payload["generated_at"] = "2026-11-01T10:00:00Z"
        cert = sign_local_qualification_certificate(
            payload,
            trust_dir=trust_dir,
            workflow_name=wf.name,
            bundle_content_digest=wf.manifest.content_digest,
            expires_at="2026-11-15T10:00:00Z",
            now=issued,
        )
        report = evaluate_run_gate(
            wf,
            bundle_dir=bundle_dir,
            deployment=_clinical_deployment(),
            effect_verifier=object(),
            trust_dir=trust_dir,
            local_qualification_cert=cert,
            require_local_qualification=True,
            now=datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc),
        )
        assert report.passed is False
        gate = report.gate(GATE_LOCAL_QUALIFICATION)
        assert gate is not None
        assert gate.passed is False
        assert "expired" in gate.detail.lower()

    def test_refuses_tampered_payload_or_signature(self, tmp_path: Path) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        _init_trust_dir(trust_dir)
        now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

        assert wf.manifest is not None
        cert = sign_local_qualification_certificate(
            _local_qual_payload(bundle_dir),
            trust_dir=trust_dir,
            workflow_name=wf.name,
            bundle_content_digest=wf.manifest.content_digest,
            now=now,
        )

        # Case 1: Tamper with payload field after signing.
        tampered = json.loads(json.dumps(cert))
        tampered["save_mode"] = "inline-save"
        report_payload = evaluate_run_gate(
            wf,
            bundle_dir=bundle_dir,
            deployment=_clinical_deployment(),
            effect_verifier=object(),
            trust_dir=trust_dir,
            local_qualification_cert=tampered,
            now=now + timedelta(minutes=5),
        )
        assert report_payload.passed is False
        g1 = report_payload.gate(GATE_LOCAL_QUALIFICATION)
        assert g1 is not None
        assert g1.passed is False
        assert "tampered" in g1.detail.lower() or "mismatch" in g1.detail.lower()

        # Case 2: Recompute payload_sha256 but keep original signature -> Ed25519 catches it.
        tampered_sig = json.loads(json.dumps(cert))
        tampered_sig["signature"]["signature_b64"] = base64.b64encode(
            b"\x00" * 64
        ).decode("ascii")
        report_sig = evaluate_run_gate(
            wf,
            bundle_dir=bundle_dir,
            deployment=_clinical_deployment(),
            effect_verifier=object(),
            trust_dir=trust_dir,
            local_qualification_cert=tampered_sig,
            now=now + timedelta(minutes=5),
        )
        assert report_sig.passed is False
        g2 = report_sig.gate(GATE_LOCAL_QUALIFICATION)
        assert g2 is not None
        assert g2.passed is False
        assert "signature invalid" in g2.detail.lower()

    def test_refuses_wrong_workflow_or_untrusted_key_or_bundle_local_trust(
        self, tmp_path: Path
    ) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        other_trust = tmp_path / "other-trust"
        _init_trust_dir(trust_dir)
        _init_trust_dir(other_trust)
        now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

        assert wf.manifest is not None
        # Signed by a different trust key.
        wrong_key_cert = sign_local_qualification_certificate(
            _local_qual_payload(bundle_dir),
            trust_dir=other_trust,
            workflow_name=wf.name,
            bundle_content_digest=wf.manifest.content_digest,
            now=now,
        )
        rep_wrong_key = evaluate_run_gate(
            wf,
            bundle_dir=bundle_dir,
            deployment=_clinical_deployment(),
            effect_verifier=object(),
            trust_dir=trust_dir,
            local_qualification_cert=wrong_key_cert,
            now=now + timedelta(minutes=5),
        )
        assert rep_wrong_key.passed is False
        assert "does not match trusted key" in (
            rep_wrong_key.gate(GATE_LOCAL_QUALIFICATION).detail  # type: ignore[union-attr]
        )

        # Signed for a different workflow name.
        wrong_wf_cert = sign_local_qualification_certificate(
            _local_qual_payload(bundle_dir),
            trust_dir=trust_dir,
            workflow_name="other-workflow",
            bundle_content_digest=wf.manifest.content_digest,
            now=now,
        )
        rep_wrong_wf = evaluate_run_gate(
            wf,
            bundle_dir=bundle_dir,
            deployment=_clinical_deployment(),
            effect_verifier=object(),
            trust_dir=trust_dir,
            local_qualification_cert=wrong_wf_cert,
            now=now + timedelta(minutes=5),
        )
        assert rep_wrong_wf.passed is False
        assert "workflow_name" in (
            rep_wrong_wf.gate(GATE_LOCAL_QUALIFICATION).detail  # type: ignore[union-attr]
        )

        # Auto-discovered cert inside bundle_dir is enforced; trust_dir inside bundle_dir is refused.
        auto_cert = sign_local_qualification_certificate(
            _local_qual_payload(bundle_dir),
            trust_dir=trust_dir,
            workflow_name=wf.name,
            bundle_content_digest=wf.manifest.content_digest,
            now=now,
        )
        (bundle_dir / DEFAULT_LOCAL_QUALIFICATION_FILENAME).write_text(
            json.dumps(auto_cert), encoding="utf-8"
        )
        rep_auto = evaluate_run_gate(
            wf,
            bundle_dir=bundle_dir,
            deployment=_clinical_deployment(),
            effect_verifier=object(),
            trust_dir=trust_dir,
            now=now + timedelta(minutes=5),
        )
        assert rep_auto.passed is True

        inside_trust = bundle_dir / "trust"
        _init_trust_dir(inside_trust)
        rep_inside = evaluate_run_gate(
            wf,
            bundle_dir=bundle_dir,
            deployment=_clinical_deployment(),
            effect_verifier=object(),
            trust_dir=inside_trust,
            now=now + timedelta(minutes=5),
        )
        assert rep_inside.passed is False
        assert "mutable bundle directory" in (
            rep_inside.gate(GATE_LOCAL_QUALIFICATION).detail  # type: ignore[union-attr]
        )
