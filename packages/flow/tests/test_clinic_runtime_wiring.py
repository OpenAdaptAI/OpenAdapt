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
    ChoiceOptionShape,
    OptionChoice,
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
    canonical_json_bytes,
    sign_local_qualification_certificate,
    verify_local_qualification_certificate,
)
from openadapt_flow.pagination import PageSnapshot, PaginationStatus
from openadapt_flow.run_gate import (
    GATE_LOCAL_QUALIFICATION,
    evaluate_run_gate,
)
from openadapt_flow.runtime.clinic_hooks import (
    MAX_MODAL_DISMISSALS,
    ClinicHooksConfig,
    PaginationHookConfig,
    TypeAheadHookConfig,
    check_clinical_modal_on_frame,
    handles_step_action,
    resolve_paginated_target,
    select_typeahead_value,
    typeahead_owns_step,
)
from openadapt_flow.runtime.effects import Effect, EffectKind
from openadapt_flow.runtime.replayer import Replayer
from openadapt_flow.typeahead import DisambiguationStatus, TypeAheadCandidate

_BUNDLE_KEY = "correct horse battery staple"


@pytest.fixture(autouse=True)
def _no_ambient_trust_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer shell's $OPENADAPT_TRUST_DIR must not leak into these tests."""
    monkeypatch.delenv("OPENADAPT_TRUST_DIR", raising=False)


_OPTION_SHAPE = ChoiceOptionShape(role="option", tag="li")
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
        lines_by_frame: Optional[dict[bytes, list[tuple[str, tuple[int, int]]]]] = None,
    ) -> None:
        self._positions = text_positions_by_frame or {}
        self._ocr = ocr_by_frame or {}
        self._lines = lines_by_frame or {}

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

    def ocr(self, png: bytes, **_kwargs: Any) -> Any:
        if png in self._lines:
            # One OCR line per (text, (x, y)): a 20px-high box starting at x.
            return [
                SimpleNamespace(text=text, region=(x, y - 10, 300, 20))
                for text, (x, y) in self._lines[png]
            ]
        return self._ocr.get(png, "")

    def phash_png(self, png: bytes) -> str:
        return hashlib.sha256(png).hexdigest()[:16]

    def phash_distance(self, a: str, b: str) -> int:
        return 0 if a == b else 16


class _FakeClinicBackend:
    """Fake backend supporting clinical modals, pagination, and typeahead."""

    viewport = (400, 300)

    def __init__(
        self,
        *,
        frames: Optional[list[bytes]] = None,
        pages: Optional[list[PageSnapshot]] = None,
        modal: Any = None,
        candidates_sequence: Optional[list[list[TypeAheadCandidate]]] = None,
        readback_override: Optional[str] = None,
        stuck_pagination: bool = False,
        selection_fields_override: Optional[dict[str, Any]] = None,
    ) -> None:
        self._frames = frames or [_FAKE_PNG_1]
        self._pages = pages or []
        self._page_idx = 0
        # A list is a modal stack: dismissing the top one reveals the next.
        self._modal_stack: list[Any] = (
            list(modal) if isinstance(modal, list) else ([modal] if modal else [])
        )
        self._selection_fields_override = selection_fields_override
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
        self.choice_calls: list[str] = []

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
        return self._modal_stack[0] if self._modal_stack else None

    def dismiss_modal(self, button: str) -> None:
        self.dismissed_modals.append(button)
        if self._modal_stack:
            self._modal_stack.pop(0)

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

    # ChoiceBackend surface, so a SELECT_OPTION step's own choice contract
    # holds. Records calls: the guarded choice path, not the typeahead hook.
    def choose_option(
        self, contract: Any, wanted: str, *, point: tuple[int, int]
    ) -> dict[str, Any]:
        self.choice_calls.append(wanted)
        return {"shown": wanted, "committed": wanted}

    def confirm_choice(self) -> bool:
        return True

    def read_typeahead_selection(self) -> Optional[dict[str, Any]]:
        if self._selection_fields_override is not None:
            return dict(self._selection_fields_override)
        if not self.selected_candidates:
            return None
        return dict(self.selected_candidates[-1].fields)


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

    @pytest.mark.parametrize(
        ("title", "named"),
        [("Penicillin allergy", True), ("Session timeout", False), (None, False)],
    )
    def test_a_failed_screen_check_names_the_alert_that_opened_with_the_click(
        self, tmp_path: Path, title: Optional[str], named: bool
    ) -> None:
        """The run ends at the click, so no later pre-step guard sees the alert."""
        backend = _FakeClinicBackend(frames=[_FAKE_PNG_1])
        click = backend.click

        def click_and_open(*args: Any, **kwargs: Any) -> Any:
            if title is not None:
                backend._modal_stack.append(ModalSnapshot(title=title, buttons=("OK",)))
            return click(*args, **kwargs)

        backend.click = click_and_open  # type: ignore[method-assign]
        step = Step(
            id="open_chart",
            intent="Click Open",
            action=ActionKind.CLICK,
            anchor=Anchor(
                template="open.png",
                region=(100, 60, 80, 40),
                click_point=(120, 80),
                ocr_text="Open",
            ),
            expect=[
                Postcondition(
                    kind=PostconditionKind.TEXT_PRESENT,
                    text="No encounters yet",
                    timeout_s=0,
                )
            ],
        )
        report = Replayer(
            backend,
            vision=_FakeVision(
                text_positions_by_frame={_FAKE_PNG_1: {"Open": (120, 80)}}
            ),
            use_structural=False,
            clinic_hooks=ClinicHooksConfig(allow_dismiss_benign_modals=True),
        ).run(
            Workflow(name="chart", steps=[step]),
            bundle_dir=tmp_path,
            run_dir=tmp_path / "run",
        )

        assert report.success is False
        (result,) = report.results
        assert result.postconditions_ok is False
        assert "expected screen state not reached" in (result.error or "")
        assert ("drug_allergy_warning" in (result.error or "")) is named
        assert result.safety_halt is True
        assert len(backend.clicks) == 1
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
            },
            lines_by_frame={
                _FAKE_PNG_2: [
                    ("MRN-202 Maria Garcia", (40, 120)),
                    ("MRN-203 Lee Chen", (40, 160)),
                ]
            },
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

    @pytest.mark.parametrize(
        ("open_y", "clicked"),
        [(120, False), (160, True)],
        ids=["resolver-picks-row-1-refused", "resolver-picks-row-2-clicks"],
    )
    def test_per_row_open_click_is_bound_to_the_found_row(
        self, tmp_path: Path, open_y: int, clicked: bool
    ) -> None:
        """Target on page 2, row 2: an "Open" that resolves on row 1 is refused."""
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
                    {"mrn": "MRN-301", "patient": "Ann Lee"},
                    {"mrn": "MRN-302", "patient": "Maria Garcia"},
                ],
                header_text="3-4 of 4",
                has_next=False,
            ),
        ]
        backend = _FakeClinicBackend(frames=[_FAKE_PNG_1, _FAKE_PNG_2], pages=pages)
        vision = _FakeVision(
            # The per-row anchor has no row identity: the resolver picks one
            # "Open" on the new page, row 1 (y=120) or row 2 (y=160).
            text_positions_by_frame={_FAKE_PNG_2: {"Open": (300, open_y)}},
            lines_by_frame={
                _FAKE_PNG_2: [
                    ("MRN-301 Ann Lee Open", (40, 120)),
                    ("MRN-302 Maria Garcia Open", (40, 160)),
                ]
            },
        )
        wf = Workflow(
            name="worklist-open",
            steps=[
                Step(
                    id="open_row",
                    intent="Open the chart of patient MRN-302",
                    action=ActionKind.CLICK,
                    timeout_s=0.1,
                    anchor=Anchor(
                        template="open.png",
                        region=(280, 145, 40, 30),
                        click_point=(300, 160),
                        ocr_text="Open",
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
                    "open_row": PaginationHookConfig(
                        key_fields=("mrn",),
                        max_pages=5,
                        target_match={"mrn": "MRN-302"},
                    )
                }
            ),
        )
        report = replayer.run(wf, bundle_dir=tmp_path, run_dir=tmp_path / "run")

        pag_res = replayer._last_pagination_resolution
        assert pag_res.found is True
        assert pag_res.page_index == 1
        assert report.success is clicked
        if clicked:
            assert backend.clicks == [(300, 160)]
        else:
            assert backend.clicks == []
            step_result = report.results[0]
            assert step_result.safety_halt is True
            assert "does not show the found row" in (step_result.error or "")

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
                    choice=OptionChoice(
                        kind="listed_option",
                        label="Maria Garcia",
                        readback="control_text",
                        option=_OPTION_SHAPE,
                    ),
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
        assert backend.choice_calls == []
        assert [c.candidate_id for c in backend.selected_candidates] == ["c1"]
        assert backend.focused_value == "Maria Garcia (04/12/1980)"

    def test_replayer_halts_on_typeahead_readback_mismatch(
        self, tmp_path: Path
    ) -> None:
        backend = _FakeClinicBackend(
            frames=[_FAKE_PNG_1],
            candidates_sequence=[[_SMITH_A], [_SMITH_A]],
            readback_override="Wrong Patient (01/01/1970)",
        )
        step = _picker_step()
        hooks = _typeahead_hooks(secondary_keys={"dob": "1980-04-12"})
        _replayer, report = _run_picker(tmp_path, backend, step, hooks)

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


# ---------------------------------------------------------------------------
# 5. Adversarial probes (Grok review of PR #2771)
# ---------------------------------------------------------------------------

_NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


def _resign(cert: dict[str, Any], private_key: Ed25519PrivateKey) -> dict[str, Any]:
    """Re-sign ``cert`` as-is (no binding added), as a key holder could."""
    unsigned = {k: v for k, v in cert.items() if k != "signature"}
    canonical = canonical_json_bytes(unsigned)
    signed = dict(unsigned)
    signed["signature"] = dict(cert["signature"])
    signed["signature"]["payload_sha256"] = hashlib.sha256(canonical).hexdigest()
    signed["signature"]["signature_b64"] = base64.b64encode(
        private_key.sign(canonical)
    ).decode("ascii")
    return signed


def _gate(wf: Workflow, bundle_dir: Path, **kwargs: Any) -> tuple[bool, str]:
    report = evaluate_run_gate(
        wf,
        bundle_dir=bundle_dir,
        deployment=_clinical_deployment(),
        effect_verifier=object(),
        now=kwargs.pop("now", _NOW + timedelta(minutes=5)),
        **kwargs,
    )
    gate = report.gate(GATE_LOCAL_QUALIFICATION)
    assert gate is not None
    return gate.passed, gate.detail


def _signed_cert(
    wf: Workflow, bundle_dir: Path, trust_dir: Path, **payload_overrides: Any
) -> dict[str, Any]:
    assert wf.manifest is not None
    payload = _local_qual_payload(bundle_dir)
    payload.update(payload_overrides)
    return sign_local_qualification_certificate(
        payload,
        trust_dir=trust_dir,
        workflow_name=wf.name,
        bundle_content_digest=wf.manifest.content_digest,
        now=_NOW,
    )


class TestLocalQualificationGateFailsClosed:
    """Item 1: a configured trust root makes a missing certificate a refusal."""

    def test_no_trust_config_and_no_cert_is_not_required(self, tmp_path: Path) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        passed, detail = _gate(wf, bundle_dir)
        assert passed is True
        assert "no local trust root" in detail

    def test_explicit_trust_dir_without_cert_refuses(self, tmp_path: Path) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        _init_trust_dir(trust_dir)
        passed, detail = _gate(wf, bundle_dir, trust_dir=trust_dir)
        assert passed is False
        assert "missing" in detail

    def test_env_trust_dir_without_cert_refuses(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        _init_trust_dir(trust_dir)
        monkeypatch.setenv("OPENADAPT_TRUST_DIR", str(trust_dir))
        passed, detail = _gate(wf, bundle_dir)
        assert passed is False
        assert "missing" in detail

    def test_required_without_trust_or_cert_refuses(self, tmp_path: Path) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        passed, _detail = _gate(wf, bundle_dir, require_local_qualification=True)
        assert passed is False

    def test_deleting_bundle_cert_cannot_bypass_env_trust_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        _init_trust_dir(trust_dir)
        monkeypatch.setenv("OPENADAPT_TRUST_DIR", str(trust_dir))
        cert_path = bundle_dir / DEFAULT_LOCAL_QUALIFICATION_FILENAME
        cert_path.write_text(
            json.dumps(_signed_cert(wf, bundle_dir, trust_dir)), encoding="utf-8"
        )
        assert _gate(wf, bundle_dir)[0] is True
        cert_path.unlink()
        passed, detail = _gate(wf, bundle_dir)
        assert passed is False
        assert "missing" in detail

    def test_verify_with_missing_cert_file_refuses(self, tmp_path: Path) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        _init_trust_dir(trust_dir)
        status = verify_local_qualification_certificate(
            tmp_path / "absent.json",
            trust_dir=trust_dir,
            workflow_name=wf.name,
            bundle_dir=bundle_dir,
            bundle_content_digest="abc",
        )
        assert status.admitted is False


class TestLocalQualificationBindsBundleContent:
    """Item 2: a certificate admits only the exact sealed bundle content."""

    def test_signing_requires_bundle_content_digest(self, tmp_path: Path) -> None:
        trust_dir = tmp_path / "user-trust"
        _init_trust_dir(trust_dir)
        with pytest.raises(ValueError, match="bundle_content_digest"):
            sign_local_qualification_certificate(
                _local_qual_payload(tmp_path), trust_dir=trust_dir, workflow_name="w"
            )

    def test_name_only_certificate_is_refused(self, tmp_path: Path) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        key = _init_trust_dir(trust_dir)
        cert = _signed_cert(wf, bundle_dir, trust_dir)
        del cert["bundle_content_digest"]
        passed, detail = _gate(
            wf,
            bundle_dir,
            trust_dir=trust_dir,
            local_qualification_cert=_resign(cert, key),
        )
        assert passed is False
        assert "bundle_content_digest" in detail

    def test_target_basename_certificate_for_other_path_is_refused(
        self, tmp_path: Path
    ) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        key = _init_trust_dir(trust_dir)
        cert = _signed_cert(
            wf,
            bundle_dir,
            trust_dir,
            target=f"/some/other/host/path/{bundle_dir.name}",
        )
        # The shape ``openadapt qualify --local`` writes: target only.
        del cert["bundle_content_digest"]
        del cert["workflow_name"]
        passed, _detail = _gate(
            wf,
            bundle_dir,
            trust_dir=trust_dir,
            local_qualification_cert=_resign(cert, key),
        )
        assert passed is False

    def test_digest_of_other_bundle_is_refused(self, tmp_path: Path) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        _init_trust_dir(trust_dir)
        cert = sign_local_qualification_certificate(
            _local_qual_payload(bundle_dir),
            trust_dir=trust_dir,
            workflow_name=wf.name,
            bundle_content_digest="0" * 64,
            now=_NOW,
        )
        passed, detail = _gate(
            wf, bundle_dir, trust_dir=trust_dir, local_qualification_cert=cert
        )
        assert passed is False
        assert "does not match" in detail

    def test_unsealed_workflow_is_refused(self, tmp_path: Path) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        _init_trust_dir(trust_dir)
        status = verify_local_qualification_certificate(
            _signed_cert(wf, bundle_dir, trust_dir),
            trust_dir=trust_dir,
            workflow_name=wf.name,
            bundle_dir=bundle_dir,
            bundle_content_digest=None,
            now=_NOW,
        )
        assert status.admitted is False
        assert "sealed manifest" in status.detail


class TestMalformedLocalQualificationRefusesCleanly:
    """Item 3: malformed certificates are refused, never raised."""

    @pytest.mark.parametrize("ttl", [1e20, float("inf"), float("nan"), 1e300])
    def test_overflowing_or_non_finite_ttl_is_refused(
        self, tmp_path: Path, ttl: float
    ) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        _init_trust_dir(trust_dir)
        assert wf.manifest is not None
        payload = _local_qual_payload(bundle_dir)
        payload["bundle_content_digest"] = wf.manifest.content_digest
        payload["valid_for_seconds"] = ttl
        # Python's json writes and reads NaN / Infinity; the bundle file can
        # carry them, unsigned, written by anyone with write access.
        cert_path = bundle_dir / DEFAULT_LOCAL_QUALIFICATION_FILENAME
        cert_path.write_text(json.dumps(payload), encoding="utf-8")
        passed, _detail = _gate(wf, bundle_dir, trust_dir=trust_dir)
        assert passed is False

    def test_non_list_checks_are_refused(self, tmp_path: Path) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        _init_trust_dir(trust_dir)
        cert = _signed_cert(
            wf,
            bundle_dir,
            trust_dir,
            checks={"save_mode_contract": {"passed": False}},
        )
        passed, detail = _gate(
            wf, bundle_dir, trust_dir=trust_dir, local_qualification_cert=cert
        )
        assert passed is False
        assert "must be a list" in detail

    def test_missing_checks_are_refused(self, tmp_path: Path) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        key = _init_trust_dir(trust_dir)
        cert = _signed_cert(wf, bundle_dir, trust_dir)
        del cert["checks"]
        passed, _detail = _gate(
            wf,
            bundle_dir,
            trust_dir=trust_dir,
            local_qualification_cert=_resign(cert, key),
        )
        assert passed is False

    def test_future_generated_at_is_refused(self, tmp_path: Path) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        _init_trust_dir(trust_dir)
        cert = _signed_cert(
            wf,
            bundle_dir,
            trust_dir,
            generated_at="2099-01-01T00:00:00Z",
            expires_at="2099-02-01T00:00:00Z",
        )
        passed, detail = _gate(
            wf, bundle_dir, trust_dir=trust_dir, local_qualification_cert=cert
        )
        assert passed is False
        assert "future" in detail

    def test_small_clock_skew_is_tolerated(self, tmp_path: Path) -> None:
        wf, bundle_dir = _build_sealed_clinical_bundle(tmp_path)
        trust_dir = tmp_path / "user-trust"
        _init_trust_dir(trust_dir)
        cert = _signed_cert(wf, bundle_dir, trust_dir)
        passed, detail = _gate(
            wf,
            bundle_dir,
            trust_dir=trust_dir,
            local_qualification_cert=cert,
            now=_NOW - timedelta(seconds=60),
        )
        assert passed is True, detail


def _picker_step(**overrides: Any) -> Step:
    fields: dict[str, Any] = dict(
        id="pick_patient",
        intent="Select patient from typeahead",
        action=ActionKind.SELECT_OPTION,
        param="patient_name",
        choice=OptionChoice(
            kind="listed_option",
            label="Smith, John",
            readback="control_text",
            option=_OPTION_SHAPE,
        ),
        anchor=Anchor(
            template="picker.png",
            region=(160, 85, 160, 30),
            click_point=(200, 100),
            ocr_text="Patient",
        ),
    )
    fields.update(overrides)
    return Step(**fields)


def _typeahead_hooks(**cfg: Any) -> ClinicHooksConfig:
    base: dict[str, Any] = dict(
        primary_key="name",
        secondary_keys={"dob": "1980-04-12"},
        timeout_s=1.0,
        poll_interval_s=0.005,
        settle_polls=2,
    )
    base.update(cfg)
    return ClinicHooksConfig(
        typeahead_by_step={"pick_patient": TypeAheadHookConfig(**base)}
    )


_SMITH_A = TypeAheadCandidate(
    label="Smith, John",
    fields={"name": "Smith, John", "dob": "1980-04-12", "mrn": "1023"},
    candidate_id="a",
    index=0,
)
_SMITH_B = TypeAheadCandidate(
    label="Smith, John",
    fields={"name": "Smith, John", "dob": "1975-09-03", "mrn": "10234"},
    candidate_id="b",
    index=1,
)


def _run_picker(
    tmp_path: Path, backend: Any, step: Step, hooks: ClinicHooksConfig
) -> tuple[Replayer, Any]:
    replayer = Replayer(
        backend,
        vision=_FakeVision(
            text_positions_by_frame={_FAKE_PNG_1: {"Patient": (200, 100)}}
        ),
        use_structural=False,
        clinic_hooks=hooks,
    )
    report = replayer.run(
        Workflow(name="picker", steps=[step]),
        params={"patient_name": "Smith, John"},
        bundle_dir=tmp_path,
        run_dir=tmp_path / "run",
    )
    return replayer, report


class TestTypeaheadKeepsSelectionContract:
    """Item 4: the hook never bypasses contracts or guarded delivery."""

    def test_choice_contract_refusal_survives_typeahead_entry(self) -> None:
        backend = _FakeClinicBackend()
        step = _picker_step()
        wf = Workflow(name="picker", steps=[step])
        plain = Replayer(backend, vision=_FakeVision(), use_structural=False)
        hooked = Replayer(
            backend,
            vision=_FakeVision(),
            use_structural=False,
            clinic_hooks=_typeahead_hooks(),
        )
        for replayer in (plain, hooked):
            replayer.production_qualification_guard = object()
        expected = plain._selection_contract_error(step, wf)
        assert expected is not None
        assert "typed delivery receipt" in expected
        assert hooked._selection_contract_error(step, wf) == expected

    @pytest.mark.parametrize("action", [ActionKind.CLICK, ActionKind.TYPE])
    def test_hook_never_owns_non_select_steps(self, action: ActionKind) -> None:
        replayer = Replayer(
            _FakeClinicBackend(),
            vision=_FakeVision(),
            use_structural=False,
            clinic_hooks=_typeahead_hooks(),
        )
        step = _picker_step(action=action, param=None, text="Smith, John", choice=None)
        wf = Workflow(name="picker", steps=[step])
        assert handles_step_action(replayer, step, wf) is False

    def test_type_step_in_config_runs_plain_type_path(self, tmp_path: Path) -> None:
        backend = _FakeClinicBackend(candidates_sequence=[[_SMITH_A]])
        step = Step(
            id="pick_patient",
            intent="Type patient name",
            action=ActionKind.TYPE,
            text="Smith, John",
        )
        replayer = Replayer(
            backend,
            vision=_FakeVision(),
            use_structural=False,
            clinic_hooks=_typeahead_hooks(),
        )
        replayer.run(
            Workflow(name="picker", steps=[step]),
            bundle_dir=tmp_path,
            run_dir=tmp_path / "run",
        )
        assert backend.selected_candidates == []
        assert getattr(replayer, "_last_typeahead_selection", None) is None

    @pytest.mark.parametrize(
        "overrides",
        [{"risk": "irreversible"}, {"identity_armed": True}],
        ids=["consequential", "identity_armed"],
    )
    def test_consequential_or_identity_armed_steps_take_guarded_path(
        self, tmp_path: Path, overrides: dict[str, Any]
    ) -> None:
        backend = _FakeClinicBackend(
            frames=[_FAKE_PNG_1], candidates_sequence=[[_SMITH_A, _SMITH_B]]
        )
        step = _picker_step(**overrides)
        replayer, report = _run_picker(tmp_path, backend, step, _typeahead_hooks())
        wf = Workflow(name="picker", steps=[step])
        assert typeahead_owns_step(replayer, step, wf) is False
        del report
        # The hook never typed, clicked or selected anything raw; the step
        # went to the Replayer's own guarded choice path.
        assert getattr(replayer, "_last_typeahead_selection", None) is None
        assert backend.typed == []
        assert backend.clicks == []
        assert backend.selected_candidates == []

    def test_owned_step_refuses_under_production_guard(self) -> None:
        replayer = Replayer(
            _FakeClinicBackend(),
            vision=_FakeVision(),
            use_structural=False,
            clinic_hooks=_typeahead_hooks(),
        )
        replayer.production_qualification_guard = object()
        step = _picker_step()
        wf = Workflow(name="picker", steps=[step])
        assert typeahead_owns_step(replayer, step, wf) is True
        error = replayer._selection_contract_error(step, wf)
        assert error is not None
        assert "typed delivery receipt" in error


class TestTypeaheadCatchesWrongPatient:
    """Item 5: read-back verifies identifying keys and the list before click."""

    def test_click_landing_on_same_name_other_patient_is_refused(self) -> None:
        backend = _FakeClinicBackend(candidates_sequence=[[_SMITH_A, _SMITH_B]])
        landed: list[TypeAheadCandidate] = []

        def misdirected_select(_wanted: TypeAheadCandidate) -> None:
            landed.append(_SMITH_B)
            backend.focused_value = _SMITH_B.label

        res = select_typeahead_value(
            backend,
            _picker_step(),
            "Smith, John",
            primary_key="name",
            secondary_keys={"dob": "1980-04-12"},
            timeout_s=1.0,
            poll_interval_s=0.005,
            settle_polls=2,
            select_candidate=misdirected_select,
            read_selected_fields=lambda: dict(landed[-1].fields),
        )
        assert landed == [_SMITH_B]
        assert res.readback_value == "Smith, John"
        assert res.ok is False
        assert "wrong record" in res.reason

    def test_replayer_halts_on_wrong_patient_dob_after_selection(
        self, tmp_path: Path
    ) -> None:
        backend = _FakeClinicBackend(
            frames=[_FAKE_PNG_1],
            candidates_sequence=[[_SMITH_A, _SMITH_B]],
            selection_fields_override=dict(_SMITH_B.fields),
        )
        _replayer, report = _run_picker(
            tmp_path, backend, _picker_step(), _typeahead_hooks()
        )
        assert report.success is False
        assert report.results[0].safety_halt is True
        assert report.results[0].input_verified is False

    def test_candidates_changing_before_click_are_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import openadapt_flow.runtime.clinic_hooks as hooks_mod
        from openadapt_flow.typeahead import DisambiguationResult

        # Disambiguation settled on candidate A; the list then re-renders
        # (A moves down a row) before the click is committed.
        settled = DisambiguationResult(
            status=DisambiguationStatus.SELECTED,
            selected=_SMITH_A,
            matched_candidates=(_SMITH_A,),
            attempts=2,
            reason="unique primary and secondary key match",
        )
        monkeypatch.setattr(
            hooks_mod, "_run_disambiguate_sync", lambda *a, **k: settled
        )
        moved = TypeAheadCandidate(
            label=_SMITH_A.label,
            fields=dict(_SMITH_A.fields),
            candidate_id="a",
            index=1,
        )
        backend = _FakeClinicBackend()
        res = select_typeahead_value(
            backend,
            _picker_step(),
            "Smith, John",
            primary_key="name",
            secondary_keys={"dob": "1980-04-12"},
            fetch_candidates=lambda: [_SMITH_B, moved],
        )
        assert res.ok is False
        assert "changed" in res.reason
        assert backend.selected_candidates == []

    def test_coordinate_fallback_is_refused(self) -> None:
        with_xy = TypeAheadCandidate(
            label="Smith, John",
            fields={"name": "Smith, John", "dob": "1980-04-12", "x": 10, "y": 20},
        )

        class _NoSelector:
            clicks: list[tuple[int, int]] = []

            def click(self, x: int, y: int) -> None:
                self.clicks.append((x, y))

            def type_text(self, _text: str) -> None:
                return None

            def read_typeahead_candidates(self) -> list[TypeAheadCandidate]:
                return [with_xy]

        backend = _NoSelector()
        res = select_typeahead_value(
            backend,
            _picker_step(),
            "Smith, John",
            primary_key="name",
            secondary_keys={"dob": "1980-04-12"},
            timeout_s=1.0,
            poll_interval_s=0.005,
            settle_polls=2,
        )
        assert res.ok is False
        assert backend.clicks == []

    def test_identity_keys_without_structured_readback_are_refused(self) -> None:
        class _LabelOnly(_FakeClinicBackend):
            read_typeahead_selection = None  # type: ignore[assignment]

        backend = _LabelOnly(candidates_sequence=[[_SMITH_A, _SMITH_B]])
        res = select_typeahead_value(
            backend,
            _picker_step(),
            "Smith, John",
            primary_key="name",
            secondary_keys={"dob": "1980-04-12"},
            timeout_s=1.0,
            poll_interval_s=0.005,
            settle_polls=2,
        )
        assert res.ok is False
        assert "structured read-back" in res.reason
        assert backend.selected_candidates == []

    def test_correct_patient_verifies_identity(self, tmp_path: Path) -> None:
        backend = _FakeClinicBackend(
            frames=[_FAKE_PNG_1], candidates_sequence=[[_SMITH_A, _SMITH_B]]
        )
        replayer, report = _run_picker(
            tmp_path, backend, _picker_step(), _typeahead_hooks()
        )
        assert report.success is True, report.results[0].error
        assert [c.candidate_id for c in backend.selected_candidates] == ["a"]
        assert replayer._last_typeahead_selection.identity_verified is True


class TestPaginationMatchesExactlyAndOnlyWhenConfigured:
    """Item 6: exact, unique matches on key fields; explicit steps only."""

    @staticmethod
    def _pages(*pages: list[dict[str, Any]]) -> Any:
        snaps = [
            PageSnapshot(rows=rows, has_next=i + 1 < len(pages))
            for i, rows in enumerate(pages)
        ]
        return lambda idx: snaps[idx] if idx < len(snaps) else None

    def test_name_target_does_not_stop_on_prefix_match(self) -> None:
        res = resolve_paginated_target(
            object(),
            Step(id="s", intent="Open chart", action=ActionKind.CLICK),
            key_fields=("patient",),
            target_text="Smith, John",
            fetch_page=self._pages(
                [{"patient": "Smith, Johnathan"}], [{"patient": "Smith, John"}]
            ),
        )
        assert res.found is True
        assert res.page_index == 1
        assert res.matched_row == {"patient": "Smith, John"}

    def test_mrn_target_does_not_match_longer_mrn(self) -> None:
        res = resolve_paginated_target(
            object(),
            Step(id="s", intent="Open chart", action=ActionKind.CLICK),
            key_fields=("mrn",),
            target_match={"mrn": "1023"},
            fetch_page=self._pages([{"mrn": "10234"}], [{"mrn": "51023"}]),
        )
        assert res.found is False

    def test_target_text_ignores_non_key_columns(self) -> None:
        res = resolve_paginated_target(
            object(),
            Step(id="s", intent="Open chart", action=ActionKind.CLICK),
            key_fields=("mrn",),
            target_text="1023",
            fetch_page=self._pages([{"mrn": "999", "note": "1023"}]),
        )
        assert res.found is False

    def test_duplicate_matches_on_a_page_are_refused(self) -> None:
        res = resolve_paginated_target(
            object(),
            Step(id="s", intent="Open chart", action=ActionKind.CLICK),
            key_fields=("patient",),
            target_text="Smith, John",
            fetch_page=self._pages(
                [
                    {"patient": "Smith, John", "dob": "1980-04-12"},
                    {"patient": "Smith, John", "dob": "1975-09-03"},
                ]
            ),
        )
        assert res.found is False
        assert "ambiguous" in (res.reason or "")

    def test_name_only_target_on_composite_key_is_refused(self) -> None:
        # Page 0 holds a same-name patient with another DOB; a name-only
        # target would stop there.
        res = resolve_paginated_target(
            object(),
            Step(id="s", intent="Open chart", action=ActionKind.CLICK),
            key_fields=("patient", "dob"),
            target_text="Smith, John",
            fetch_page=self._pages(
                [{"patient": "Smith, John", "dob": "1975-09-03"}],
                [{"patient": "Smith, John", "dob": "1980-04-12"}],
            ),
        )
        assert res.found is False
        assert "every key field" in (res.reason or "")
        assert res.pagination.pages_visited == 0

    def test_partial_key_target_match_is_refused(self) -> None:
        res = resolve_paginated_target(
            object(),
            Step(id="s", intent="Open chart", action=ActionKind.CLICK),
            key_fields=("patient", "dob"),
            target_match={"patient": "Smith, John"},
            fetch_page=self._pages([{"patient": "Smith, John", "dob": "1975-09-03"}]),
        )
        assert res.found is False
        assert "every key field" in (res.reason or "")

    def test_full_key_target_match_finds_the_right_page(self) -> None:
        res = resolve_paginated_target(
            object(),
            Step(id="s", intent="Open chart", action=ActionKind.CLICK),
            key_fields=("patient", "dob"),
            target_match={"patient": "Smith, John", "dob": "1980-04-12"},
            fetch_page=self._pages(
                [{"patient": "Smith, John", "dob": "1975-09-03"}],
                [{"patient": "Smith, John", "dob": "1980-04-12"}],
            ),
        )
        assert res.found is True
        assert res.page_index == 1

    def test_anchor_label_is_never_the_target(self) -> None:
        step = Step(
            id="s",
            intent="Click Open",
            action=ActionKind.CLICK,
            anchor=Anchor(
                template="t.png",
                region=(0, 0, 10, 10),
                click_point=(5, 5),
                ocr_text="Open",
            ),
        )
        res = resolve_paginated_target(
            object(),
            step,
            config=PaginationHookConfig(key_fields=("action",)),
            fetch_page=self._pages([{"action": "Open"}]),
        )
        assert res.found is False
        assert "no explicit pagination target" in (res.reason or "")

    def test_unconfigured_step_never_paginates(self, tmp_path: Path) -> None:
        pages = [
            PageSnapshot(rows=[{"mrn": "M1"}], has_next=True),
            PageSnapshot(rows=[{"mrn": "M2"}], has_next=False),
        ]
        backend = _FakeClinicBackend(frames=[_FAKE_PNG_1, _FAKE_PNG_2], pages=pages)
        step = Step(
            id="open_row",
            intent="Click Open",
            action=ActionKind.CLICK,
            timeout_s=0.05,
            anchor=Anchor(
                template="row.png",
                region=(40, 100, 100, 30),
                click_point=(60, 120),
                ocr_text="Open",
            ),
        )
        replayer = Replayer(
            backend,
            vision=_FakeVision(),
            use_structural=False,
            clinic_hooks=ClinicHooksConfig(
                pagination_by_step={
                    "other_step": PaginationHookConfig(
                        key_fields=("mrn",), target_match={"mrn": "M2"}
                    )
                }
            ),
        )
        report = replayer.run(
            Workflow(name="w", steps=[step]),
            bundle_dir=tmp_path,
            run_dir=tmp_path / "run",
        )
        assert report.success is False
        assert backend._page_idx == 0
        assert "Paginated target resolution" not in (report.results[0].error or "")
        assert getattr(replayer, "_last_pagination_resolution", None) is None

    def test_retry_ladder_runs_before_pagination(self, tmp_path: Path) -> None:
        class _SlowRender(_FakeClinicBackend):
            shots = 0

            def screenshot(self) -> bytes:
                self.shots += 1
                return _FAKE_PNG_1 if self.shots <= 2 else _FAKE_PNG_2

        pages = [
            PageSnapshot(rows=[{"mrn": "M1"}], has_next=True),
            PageSnapshot(rows=[{"mrn": "M2"}], has_next=False),
        ]
        backend = _SlowRender(pages=pages)
        step = Step(
            id="open_row",
            intent="Open M2",
            action=ActionKind.CLICK,
            timeout_s=2.0,
            anchor=Anchor(
                template="row.png",
                region=(40, 100, 100, 30),
                click_point=(60, 120),
                ocr_text="M2",
            ),
        )
        replayer = Replayer(
            backend,
            # The row appears on a later settled frame of the SAME page.
            vision=_FakeVision(
                text_positions_by_frame={_FAKE_PNG_2: {"M2": (60, 120)}}
            ),
            use_structural=False,
            poll_interval_s=0.005,
            clinic_hooks=ClinicHooksConfig(
                pagination_by_step={
                    "open_row": PaginationHookConfig(
                        key_fields=("mrn",), target_match={"mrn": "M2"}
                    )
                }
            ),
        )
        report = replayer.run(
            Workflow(name="w", steps=[step]),
            bundle_dir=tmp_path,
            run_dir=tmp_path / "run",
        )
        assert report.success is True, report.results[0].error
        assert backend._page_idx == 0
        assert getattr(replayer, "_last_pagination_resolution", None) is None
        assert backend.clicks == [(60, 120)]


def _open_chart_workflow() -> Workflow:
    return Workflow(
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


class _NoModalReaderBackend(_FakeClinicBackend):
    read_modal = None  # type: ignore[assignment]


class _OcrVision(_FakeVision):
    def __init__(self, ocr: Any) -> None:
        super().__init__(
            text_positions_by_frame={_FAKE_PNG_1: {"Open Chart": (150, 90)}}
        )
        self._ocr_impl = ocr

    def ocr(self, png: bytes, **_kwargs: Any) -> Any:
        return self._ocr_impl(png)


_TIMEOUT_MODAL = ModalSnapshot(
    title="Session Timeout",
    body="Session expiring due to inactivity.",
    buttons=("Log Out", "Stay Signed In"),
)


class TestModalGuardFailsClosed:
    """Item 7: unobservable frames refuse; dismissal only from snapshots."""

    def _run(
        self, tmp_path: Path, backend: Any, vision: Any, **hook_kwargs: Any
    ) -> Any:
        replayer = Replayer(
            backend,
            vision=vision,
            use_structural=False,
            clinic_hooks=ClinicHooksConfig(check_clinical_modals=True, **hook_kwargs),
        )
        return replayer.run(
            _open_chart_workflow(), bundle_dir=tmp_path, run_dir=tmp_path / "run"
        )

    @pytest.mark.parametrize(
        "ocr",
        [
            lambda _png: (_ for _ in ()).throw(RuntimeError("ocr down")),
            lambda _png: "",
            lambda _png: None,
            lambda _png: (_ for _ in ()).throw(ImportError("no vision extra")),
        ],
        ids=["raises", "empty", "none", "import_error"],
    )
    def test_unobservable_frame_refuses(self, tmp_path: Path, ocr: Any) -> None:
        backend = _NoModalReaderBackend(frames=[_FAKE_PNG_1])
        report = self._run(tmp_path, backend, _OcrVision(ocr))
        assert report.success is False
        assert report.results[0].safety_halt is True
        assert backend.clicks == []

    def test_non_callable_ocr_refuses(self) -> None:
        outcome = check_clinical_modal_on_frame(_FAKE_PNG_1, ocr_fn="not-callable")  # type: ignore[arg-type]
        assert outcome.should_halt is True

    def test_raising_modal_reader_refuses(self, tmp_path: Path) -> None:
        def broken_reader(_png: bytes) -> Any:
            raise RuntimeError("accessibility tree unavailable")

        backend = _FakeClinicBackend(frames=[_FAKE_PNG_1])
        report = self._run(
            tmp_path,
            backend,
            _FakeVision(
                text_positions_by_frame={_FAKE_PNG_1: {"Open Chart": (150, 90)}}
            ),
            modal_reader=broken_reader,
        )
        assert report.success is False
        assert "could not observe" in (report.results[0].error or "")
        assert backend.clicks == []

    def test_allergy_alert_behind_session_timeout_is_caught(
        self, tmp_path: Path
    ) -> None:
        backend = _FakeClinicBackend(
            frames=[_FAKE_PNG_1],
            modal=[
                _TIMEOUT_MODAL,
                ModalSnapshot(
                    title="Alert",
                    body="Patient is allergic to penicillin: severe reaction.",
                    buttons=("Override", "Cancel"),
                ),
            ],
        )
        report = self._run(
            tmp_path,
            backend,
            _FakeVision(
                text_positions_by_frame={_FAKE_PNG_1: {"Open Chart": (150, 90)}}
            ),
            allow_dismiss_benign_modals=True,
        )
        assert backend.dismissed_modals == ["Stay Signed In"]
        assert report.success is False
        assert report.results[0].safety_halt is True
        assert backend.clicks == []

    def test_full_frame_ocr_never_dismisses(self, tmp_path: Path) -> None:
        frame_text = (
            "Session Timeout Your session will expire. Continue Session Log Out "
            "Patient is allergic to penicillin - severe reaction recorded"
        )
        outcome = check_clinical_modal_on_frame(frame_text, allow_dismiss_benign=True)
        assert outcome.can_dismiss is False
        assert outcome.should_halt is True

        backend = _NoModalReaderBackend(frames=[_FAKE_PNG_1])
        report = self._run(
            tmp_path,
            backend,
            _OcrVision(lambda _png: frame_text),
            allow_dismiss_benign_modals=True,
        )
        assert report.success is False
        assert backend.dismissed_modals == []
        assert backend.clicks == []

    def test_benign_text_only_frame_never_dismisses(self) -> None:
        outcome = check_clinical_modal_on_frame(
            "Session Timeout Your session will expire. Stay Signed In Log Out",
            allow_dismiss_benign=True,
        )
        assert outcome.can_dismiss is False
        assert outcome.should_halt is True

    def test_structured_timeout_with_clinical_vocabulary_is_not_dismissed(
        self,
    ) -> None:
        outcome = check_clinical_modal_on_frame(
            ModalSnapshot(
                title="Session Timeout",
                body="Session expiring. Patient allergic to penicillin.",
                buttons=("Log Out", "Stay Signed In"),
            ),
            allow_dismiss_benign=True,
        )
        assert outcome.can_dismiss is False
        assert outcome.should_halt is True

    def test_mapping_without_explicit_buttons_is_not_dismissed(self) -> None:
        outcome = check_clinical_modal_on_frame(
            {"title": "Session Timeout", "body": "Stay Signed In or Log Out"},
            allow_dismiss_benign=True,
        )
        assert outcome.can_dismiss is False

    def test_dismissals_are_bounded(self, tmp_path: Path) -> None:
        class _Sticky(_FakeClinicBackend):
            def dismiss_modal(self, button: str) -> None:
                self.dismissed_modals.append(button)

        backend = _Sticky(frames=[_FAKE_PNG_1], modal=_TIMEOUT_MODAL)
        report = self._run(
            tmp_path,
            backend,
            _FakeVision(
                text_positions_by_frame={_FAKE_PNG_1: {"Open Chart": (150, 90)}}
            ),
            allow_dismiss_benign_modals=True,
        )
        assert report.success is False
        assert len(backend.dismissed_modals) == MAX_MODAL_DISMISSALS
        assert backend.clicks == []


def test_postcondition_modal_observation_disappears_after_clear(tmp_path: Path) -> None:
    backend = _FakeClinicBackend(frames=[_FAKE_PNG_1])
    click = backend.click

    def click_and_lose_observation(*args: Any, **kwargs: Any) -> Any:
        result = click(*args, **kwargs)

        def unavailable() -> Any:
            raise RuntimeError("synthetic observation unavailable")

        backend.read_modal = unavailable  # type: ignore[method-assign]
        return result

    backend.click = click_and_lose_observation  # type: ignore[method-assign]
    step = Step(
        id="open",
        intent="Click Open",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="open.png",
            region=(100, 60, 80, 40),
            click_point=(120, 80),
            ocr_text="Open",
        ),
        expect=[
            Postcondition(
                kind=PostconditionKind.TEXT_PRESENT, text="Missing", timeout_s=0
            )
        ],
    )
    report = Replayer(
        backend,
        vision=_FakeVision(text_positions_by_frame={_FAKE_PNG_1: {"Open": (120, 80)}}),
        use_structural=False,
        clinic_hooks=ClinicHooksConfig(allow_dismiss_benign_modals=True),
    ).run(
        Workflow(name="chart", steps=[step]),
        bundle_dir=tmp_path,
        run_dir=tmp_path / "run",
    )
    assert not report.success
    result = report.results[0]
    assert result.postconditions_ok is False
    assert result.safety_halt
    assert "expected screen state not reached" in (result.error or "")
    assert "drug_allergy_warning" not in (result.error or "")
    assert len(backend.clicks) == 1
