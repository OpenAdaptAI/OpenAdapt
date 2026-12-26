"""End-State Clinical Day Capture & Risk-Ordered Verified Write-Back Pipeline.

Implements the complete end-state architecture unifying:
1. Multi-Topology ``GroundingRouter`` supporting ALL compute placements under
   one interface:
   - ``workstation`` (local CPU deterministic UIA/DOM/OCR/DINOv2 — 0 VLM calls)
   - ``lan_appliance`` (Apple Silicon MacBook Pro / Mac Studio over X25519 LAN)
   - ``phone`` (iPhone Pro / Android local 2B-3B CoreML/ExecuTorch VLM over LAN)
   - ``cloud_baa`` (HIPAA BAA-covered cloud endpoint when authorized)
2. Read-Ahead ``CapturedDayBundle`` ingestion with explicit ``not_checked``
   provenance (unread domains are NEVER treated as absent or reviewed).
3. Risk-Ordered Verified Write-Back (A/P text in unsigned note -> Diagnoses ->
   Charges) that ALWAYS leaves Sign Note / Sign Orders / Close Visit with the
   clinician as personal attestation.
4. Pre-action patient identity pinning (name + DOB + encounter_id), fresh-tab
   reopen verification (``checked_how="reopened"``), ``needs_reconciliation``
   fail-closed status (never auto-retried), and Ed25519 ``WrapReceipt``s with
   per-patient latency & safety telemetry.
"""

from __future__ import annotations

import base64
import enum
import hashlib
import json
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from playwright.sync_api import BrowserContext, Page

from openadapt.captured_day import CaptureStatus, CapturedDayBundle, CapturedEncounter, CapturedField
from openadapt.local_peer_relay import assert_local_lan_only
from openadapt.wrap_sdk import WrapBlockedError, WrapLedger, WrapOutcome, verify_wrap_receipt, wrap

__all__ = [
    "ApprovedWritePlan",
    "CapturedDayMetrics",
    "CapturedDayPipeline",
    "ComputeTopology",
    "EncounterWriteResult",
    "GroundingRouteConfig",
    "GroundingRouter",
    "WriteRiskTier",
]


class ComputeTopology(str, enum.Enum):
    WORKSTATION = "workstation"
    LAN_APPLIANCE = "lan_appliance"
    PHONE = "phone"
    CLOUD_BAA = "cloud_baa"


class WriteRiskTier(str, enum.Enum):
    """Risk-ordered write-back tiers (signing/closing ALWAYS remains clinician-only)."""

    TIER_1_UNSIGNED_AP = "tier_1_unsigned_ap"
    TIER_2_DIAGNOSES = "tier_2_diagnoses"
    TIER_3_CHARGES = "tier_3_charges"


@dataclass(frozen=True)
class GroundingRouteConfig:
    topology: ComputeTopology
    endpoint_url: str | None = None
    allow_tailscale: bool = False
    baa_signed: bool = False


class GroundingRouter:
    """Routes visual grounding across Workstation, LAN Appliance, Phone, or BAA Cloud."""

    def __init__(self, routes: list[GroundingRouteConfig]) -> None:
        self.routes = routes

    def select_active_route(self, *, requires_vlm: bool) -> GroundingRouteConfig:
        # Deterministic taught tasks run on the workstation with 0 VLM calls
        if not requires_vlm:
            for r in self.routes:
                if r.topology == ComputeTopology.WORKSTATION:
                    return r

        for r in self.routes:
            if r.topology == ComputeTopology.WORKSTATION and not requires_vlm:
                return r
            if r.topology in (ComputeTopology.LAN_APPLIANCE, ComputeTopology.PHONE) and r.endpoint_url:
                assert_local_lan_only(r.endpoint_url, allow_tailscale=r.allow_tailscale)
                return r
            if r.topology == ComputeTopology.CLOUD_BAA:
                if not r.baa_signed:
                    raise WrapBlockedError(
                        "Cloud VLM route refused: baa_signed=False",
                        code="cloud_baa_required",
                    )
                return r

        raise WrapBlockedError("No authorized grounding route available", code="no_grounding_route")


@dataclass(frozen=True)
class ApprovedWritePlan:
    encounter_id: str
    patient_id: str
    patient_name: str
    dob: str
    max_risk_tier: WriteRiskTier
    addendum_text: str = ""
    icd10_codes: list[str] = field(default_factory=list)
    cpt_code: str = ""
    clinician_approved: bool = False
    expected_note_revision_sha256: str = ""

    @classmethod
    def from_signed_approval(
        cls,
        payload: dict[str, Any],
        *,
        trusted_public_key: Ed25519PublicKey,
        now_ts: float | None = None,
    ) -> "ApprovedWritePlan":
        """Verify an Ed25519-signed, expiring write-plan approval from an upstream review service."""
        sig_b64 = str(payload.get("approval_signature_b64") or "")
        if not sig_b64:
            raise WrapBlockedError("Missing Ed25519 approval_signature_b64 on write plan", code="unsigned_approval")
        expires_at = float(payload.get("expires_at") or 0)
        now = time.time() if now_ts is None else now_ts
        if expires_at <= now:
            raise WrapBlockedError("Clinician write-plan approval has expired", code="expired_approval")
        canonical_fields = {
            k: payload[k]
            for k in (
                "encounter_id",
                "patient_id",
                "patient_name",
                "dob",
                "max_risk_tier",
                "addendum_text",
                "icd10_codes",
                "cpt_code",
                "expected_note_revision_sha256",
                "approved_by",
                "approved_at",
                "expires_at",
            )
            if k in payload
        }
        canonical_bytes = json.dumps(canonical_fields, sort_keys=True, separators=(",", ":")).encode("utf-8")
        try:
            trusted_public_key.verify(base64.b64decode(sig_b64), canonical_bytes)
        except Exception as exc:
            raise WrapBlockedError(f"Invalid Ed25519 approval signature: {exc}", code="invalid_approval_signature") from exc
        return cls(
            encounter_id=str(payload["encounter_id"]),
            patient_id=str(payload["patient_id"]),
            patient_name=str(payload["patient_name"]),
            dob=str(payload["dob"]),
            max_risk_tier=WriteRiskTier(str(payload["max_risk_tier"])),
            addendum_text=str(payload.get("addendum_text") or ""),
            icd10_codes=list(payload.get("icd10_codes") or []),
            cpt_code=str(payload.get("cpt_code") or ""),
            clinician_approved=bool(payload.get("clinician_approved", False)),
            expected_note_revision_sha256=str(payload.get("expected_note_revision_sha256") or ""),
        )


@dataclass(frozen=True)
class EncounterWriteResult:
    encounter_id: str
    patient_id: str
    status: str  # "confirmed" | "blocked_identity_drift" | "needs_reconciliation" | "not_approved"
    tiers_written: list[str]
    clinician_attestation_preserved: bool
    ed25519_verified: bool
    latency_ms: float
    detail: str = ""


@dataclass
class CapturedDayMetrics:
    total_encounters_read: int = 0
    total_writes_attempted: int = 0
    confirmed_saves: int = 0
    wrong_patient_stops: int = 0
    needs_reconciliation_count: int = 0
    failed_saves: int = 0
    avg_write_latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EMRSelectors:
    """Configurable DOM selectors so CapturedDayPipeline works on any browser EMR."""

    banner: str = "#patient-banner"
    patient_id_attr: str = "data-patient-id"
    encounter_id_attr: str = "data-encounter-id"
    patient_name_attr: str = "data-patient-name"
    dob_attr: str = "data-dob"
    note: str = "#clinical-note"
    note_status_attr: str = "data-note-status"
    labs_panel: str = "#labs-panel"
    addendum: str = "#addendum-textarea"
    icd10: str = "#icd10-input"
    cpt: str = "#cpt-select"
    save_button: str = "#btn-save-coding"
    save_status: str = "#save-status"
    persisted_selector: str = '#save-status[data-status="persisted"]'


class CapturedDayPipeline:
    """End-state OpenAdapt clinical day reader + risk-ordered verified writer."""

    def __init__(
        self,
        *,
        ledger_path: Path,
        signing_key: Ed25519PrivateKey | None = None,
        source_ehr: str = "synthetic_emr",
        selectors: EMRSelectors | None = None,
    ) -> None:
        self.ledger = WrapLedger(ledger_path)
        self._lock_db_path = Path(f"{ledger_path}.locks.sqlite3")
        self._init_reconciliation_lock_table()
        self.signing_key = signing_key or Ed25519PrivateKey.generate()
        self.source_ehr = source_ehr
        self.selectors = selectors or EMRSelectors()

    def _init_reconciliation_lock_table(self) -> None:
        with sqlite3.connect(self._lock_db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS encounter_reconciliation_locks (
                    encounter_id TEXT PRIMARY KEY,
                    patient_id TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    locked_at TEXT NOT NULL,
                    reason TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS reconciliation_lock_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    encounter_id TEXT NOT NULL,
                    clinician_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    cleared_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def _get_reconciliation_lock(self, encounter_id: str) -> dict[str, str] | None:
        with sqlite3.connect(self._lock_db_path) as conn:
            row = conn.execute(
                "SELECT encounter_id, patient_id, tier, locked_at, reason FROM encounter_reconciliation_locks WHERE encounter_id = ?",
                (encounter_id,),
            ).fetchone()
        if not row:
            return None
        return {"encounter_id": row[0], "patient_id": row[1], "tier": row[2], "locked_at": row[3], "reason": row[4]}

    def _set_reconciliation_lock(self, encounter_id: str, patient_id: str, tier: str, reason: str) -> None:
        with sqlite3.connect(self._lock_db_path) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO encounter_reconciliation_locks
                (encounter_id, patient_id, tier, locked_at, reason)
                VALUES (?, ?, ?, ?, ?)
                """,
                (encounter_id, patient_id, tier, datetime.now(timezone.utc).isoformat(), reason),
            )
            conn.commit()

    def clear_reconciliation_lock(self, encounter_id: str, *, clinician_id: str, reason: str) -> bool:
        """Explicitly clear a persistent reconciliation lock after human chart verification."""
        if not clinician_id.strip() or not reason.strip():
            raise ValueError("clinician_id and reason are required to clear a reconciliation lock.")
        with sqlite3.connect(self._lock_db_path) as conn:
            cur = conn.execute(
                "DELETE FROM encounter_reconciliation_locks WHERE encounter_id = ?",
                (encounter_id,),
            )
            if cur.rowcount > 0:
                conn.execute(
                    "INSERT INTO reconciliation_lock_audit (encounter_id, clinician_id, reason, cleared_at) VALUES (?, ?, ?, ?)",
                    (encounter_id, clinician_id.strip(), reason.strip(), datetime.now(timezone.utc).isoformat()),
                )
            conn.commit()
            return cur.rowcount > 0

    def capture_encounter_from_page(
        self,
        page: Page,
        *,
        capture_labs: bool = False,
        service_date: str = "",
    ) -> CapturedEncounter:
        """Read active encounter DOM with pre/post identity check (prevents mid-capture chart mixing)."""
        s = self.selectors
        banner = page.locator(s.banner)
        pid = banner.get_attribute(s.patient_id_attr) or ""
        eid = banner.get_attribute(s.encounter_id_attr) or ""
        pname = banner.get_attribute(s.patient_name_attr) or ""
        dob = banner.get_attribute(s.dob_attr) or ""
        vdate = banner.get_attribute("data-visit-date") or service_date
        note_text = page.locator(s.note).inner_text().strip()
        if not pid or not eid:
            raise WrapBlockedError("Blank patient_id or encounter_id on chart banner", code="capture_missing_identity")
        note_field = (
            CapturedField(status=CaptureStatus.CAPTURED, content=note_text, clinician_confirmed_reviewed=False)
            if note_text
            else CapturedField(status=CaptureStatus.FAILED, error_reason="blank_or_unloaded_note")
        )

        labs_field = CapturedField(status=CaptureStatus.NOT_CHECKED)
        if capture_labs and page.locator(s.labs_panel).count() > 0:
            labs_field = CapturedField(
                status=CaptureStatus.CAPTURED,
                content=page.locator(s.labs_panel).inner_text(),
                clinician_confirmed_reviewed=False,
            )

        # Re-read banner AFTER reading note/labs to guarantee no mid-capture chart switch
        after_pid = banner.get_attribute(s.patient_id_attr) or ""
        after_eid = banner.get_attribute(s.encounter_id_attr) or ""
        if after_pid != pid or after_eid != eid:
            raise WrapBlockedError(
                f"Mid-capture chart drift detected: started on {pid}/{eid}, ended on {after_pid}/{after_eid}",
                code="capture_identity_drift",
            )

        return CapturedEncounter(
            encounter_id=eid,
            patient_id=pid,
            patient_name=pname,
            dob=dob,
            visit_date=vdate,
            note=note_field,
            labs=labs_field,
            imaging=CapturedField(status=CaptureStatus.NOT_CHECKED),
            medications=CapturedField(status=CaptureStatus.NOT_CHECKED),
            problem_list=CapturedField(status=CaptureStatus.NOT_CHECKED),
            outside_notes=CapturedField(status=CaptureStatus.NOT_CHECKED),
        )

    def capture_day(
        self,
        page: Page,
        encounter_urls: list[str],
        *,
        service_date: str | None = None,
        capture_labs: bool = False,
    ) -> CapturedDayBundle:
        resolved_date = service_date or datetime.now(timezone.utc).date().isoformat()
        encounters: list[CapturedEncounter] = []
        for url in encounter_urls:
            page.goto(url, wait_until="networkidle")
            encounters.append(
                self.capture_encounter_from_page(
                    page,
                    capture_labs=capture_labs,
                    service_date=resolved_date,
                )
            )
        return CapturedDayBundle(service_date=resolved_date, source_ehr=self.source_ehr, encounters=encounters)

    def execute_approved_write(
        self,
        *,
        browser_context: BrowserContext,
        page: Page,
        encounter_url: str,
        plan: ApprovedWritePlan,
        merge_mode: str = "append",
        on_after_fill_before_save: Callable[[Page], None] | None = None,
    ) -> EncounterWriteResult:
        """Execute risk-ordered write-back with identity pinning, reopen check & Ed25519 receipt.

        Never clicks final Sign/Close attestation; marks unclear outcomes as
        ``needs_reconciliation`` and never auto-retries.
        """
        t0 = time.perf_counter()
        if not plan.clinician_approved:
            return EncounterWriteResult(
                encounter_id=plan.encounter_id,
                patient_id=plan.patient_id,
                status="not_approved",
                tiers_written=[],
                clinician_attestation_preserved=True,
                ed25519_verified=False,
                latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail="Clinician approval required before any write",
            )

        # Read live patient banner right before action to verify identity
        s = self.selectors
        banner = page.locator(s.banner)
        live_pid = banner.get_attribute(s.patient_id_attr) or ""
        live_eid = banner.get_attribute(s.encounter_id_attr) or ""
        live_name = banner.get_attribute(s.patient_name_attr) or ""
        live_dob = banner.get_attribute(s.dob_attr) or ""

        tier_order = [
            WriteRiskTier.TIER_1_UNSIGNED_AP,
            WriteRiskTier.TIER_2_DIAGNOSES,
            WriteRiskTier.TIER_3_CHARGES,
        ]
        allowed_tiers = tier_order[: tier_order.index(plan.max_risk_tier) + 1]
        icd_csv = ", ".join(plan.icd10_codes)

        def _assert_banner_matches(target_page: Page, stage: str) -> None:
            b = target_page.locator(s.banner)
            cur = (
                b.get_attribute(s.patient_id_attr) or "",
                b.get_attribute(s.encounter_id_attr) or "",
                b.get_attribute(s.patient_name_attr) or "",
                b.get_attribute(s.dob_attr) or "",
            )
            exp = (plan.patient_id, plan.encounter_id, plan.patient_name, plan.dob)
            if cur != exp:
                raise WrapBlockedError(
                    f"Patient identity mismatch at {stage}: expected {exp}, saw {cur}",
                    code="identity_drift_pre_save",
                )

        # Persistent reconciliation lock: NEVER allow retry on an encounter with an unclear prior save
        # even if a field changed and would produce a new payload_hash!
        active_lock = self._get_reconciliation_lock(plan.encounter_id)
        if active_lock is not None:
            return EncounterWriteResult(
                encounter_id=plan.encounter_id,
                patient_id=plan.patient_id,
                status="needs_reconciliation",
                tiers_written=[],
                clinician_attestation_preserved=True,
                ed25519_verified=False,
                latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail=f"Persistent reconciliation lock active since {active_lock['locked_at']}: {active_lock['reason']}",
            )

        if merge_mode not in {"append", "overwrite_if_empty", "force_overwrite"}:
            raise ValueError(f"Unsupported merge_mode: {merge_mode!r}")

        # Verify unsigned note status and optional note-revision binding BEFORE touching any field!
        note_loc = page.locator(s.note)
        if note_loc.count() > 0:
            note_status = (note_loc.get_attribute(s.note_status_attr) or "").strip().lower()
            if note_status in {"signed", "locked", "closed", "finalized"}:
                return EncounterWriteResult(
                    encounter_id=plan.encounter_id,
                    patient_id=plan.patient_id,
                    status="blocked_signed_note",
                    tiers_written=[],
                    clinician_attestation_preserved=True,
                    ed25519_verified=False,
                    latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                    detail=f"Refusing write to non-unsigned note (status={note_status!r}).",
                )
            if plan.expected_note_revision_sha256:
                live_note_hash = hashlib.sha256((note_loc.inner_text() or "").strip().encode("utf-8")).hexdigest()[:16]
                if live_note_hash != plan.expected_note_revision_sha256:
                    return EncounterWriteResult(
                        encounter_id=plan.encounter_id,
                        patient_id=plan.patient_id,
                        status="blocked_stale_note",
                        tiers_written=[],
                        clinician_attestation_preserved=True,
                        ed25519_verified=False,
                        latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                        detail=f"Note revision changed since approval (expected {plan.expected_note_revision_sha256}, saw {live_note_hash}).",
                    )

        # Snapshot current on-screen fields so we NEVER silently overwrite clinician text
        # AND so A -> B -> A revert is NOT skipped as a ledger replay!
        existing_addendum = page.locator(s.addendum).input_value()
        existing_icd10 = page.locator(s.icd10).input_value()
        existing_cpt = page.locator(s.cpt).input_value()

        # Never silently overwrite an existing CPT charge in append or overwrite_if_empty modes!
        if WriteRiskTier.TIER_3_CHARGES in allowed_tiers and plan.cpt_code:
            if existing_cpt.strip() and existing_cpt.strip() != plan.cpt_code and merge_mode != "force_overwrite":
                return EncounterWriteResult(
                    encounter_id=plan.encounter_id,
                    patient_id=plan.patient_id,
                    status="blocked_existing_content",
                    tiers_written=[],
                    clinician_attestation_preserved=True,
                    ed25519_verified=False,
                    latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                    detail=f"Existing CPT {existing_cpt!r} present; refusing overwrite with {plan.cpt_code!r} in merge_mode={merge_mode!r}.",
                )

        # Compute non-destructive target values according to merge_mode
        target_addendum = plan.addendum_text
        if WriteRiskTier.TIER_1_UNSIGNED_AP in allowed_tiers and plan.addendum_text:
            if existing_addendum.strip():
                if merge_mode == "overwrite_if_empty":
                    return EncounterWriteResult(
                        encounter_id=plan.encounter_id,
                        patient_id=plan.patient_id,
                        status="blocked_existing_content",
                        tiers_written=[],
                        clinician_attestation_preserved=True,
                        ed25519_verified=False,
                        latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                        detail="Existing addendum text present; refusing silent overwrite (merge_mode=overwrite_if_empty).",
                    )
                if merge_mode == "append":
                    existing_paragraphs = [p.strip() for p in existing_addendum.split("\n\n") if p.strip()]
                    if plan.addendum_text.strip() in existing_paragraphs:
                        target_addendum = existing_addendum
                    else:
                        target_addendum = f"{existing_addendum.rstrip()}\n\n{plan.addendum_text.strip()}"

        target_icd_csv = icd_csv
        if WriteRiskTier.TIER_2_DIAGNOSES in allowed_tiers and icd_csv:
            if existing_icd10.strip():
                if merge_mode == "overwrite_if_empty":
                    return EncounterWriteResult(
                        encounter_id=plan.encounter_id,
                        patient_id=plan.patient_id,
                        status="blocked_existing_content",
                        tiers_written=[],
                        clinician_attestation_preserved=True,
                        ed25519_verified=False,
                        latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                        detail="Existing ICD-10 codes present; refusing silent overwrite (merge_mode=overwrite_if_empty).",
                    )
                if merge_mode == "append":
                    prev_codes = [c.strip() for c in existing_icd10.split(",") if c.strip()]
                    merged_codes = list(dict.fromkeys([*prev_codes, *plan.icd10_codes]))
                    target_icd_csv = ", ".join(merged_codes)

        prior_state_hash = hashlib.sha256(
            json.dumps(
                {
                    "addendum": existing_addendum,
                    "icd10": existing_icd10,
                    "cpt": existing_cpt,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()[:12]

        payload_hash = hashlib.sha256(
            json.dumps(
                {
                    "tier": plan.max_risk_tier.value,
                    "merge_mode": merge_mode,
                    "addendum": target_addendum,
                    "icd10": target_icd_csv,
                    "cpt": plan.cpt_code,
                    "prior_state": prior_state_hash,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()[:16]

        def _perform_write(
            *,
            patient_id: str,
            encounter_id: str,
            patient_name: str,
            dob: str,
            payload_sha256: str,
        ) -> dict[str, Any]:
            def _assert_no_unapproved_higher_tier_dirty(stage: str) -> None:
                if WriteRiskTier.TIER_2_DIAGNOSES not in allowed_tiers and page.locator(s.icd10).input_value().strip():
                    raise WrapBlockedError(
                        f"Unapproved ICD-10 field is non-empty at {stage} on a Tier-1-only write; refusing shared Save.",
                        code="unapproved_higher_tier_dirty",
                    )
                if WriteRiskTier.TIER_3_CHARGES not in allowed_tiers and page.locator(s.cpt).input_value().strip():
                    raise WrapBlockedError(
                        f"Unapproved CPT charge field is non-empty at {stage} on a lower-tier write; refusing shared Save.",
                        code="unapproved_higher_tier_dirty",
                    )

            # Block shared-Save submission if unapproved higher-tier fields are already populated/dirty!
            _assert_no_unapproved_higher_tier_dirty("pre_fill")

            # CRITICAL: Verify patient identity BEFORE filling ANY field (prevents autosave on wrong chart!)
            _assert_banner_matches(page, "pre_fill")

            written: list[str] = []
            if WriteRiskTier.TIER_1_UNSIGNED_AP in allowed_tiers and target_addendum:
                page.fill(s.addendum, target_addendum)
                written.append(WriteRiskTier.TIER_1_UNSIGNED_AP.value)
            if WriteRiskTier.TIER_2_DIAGNOSES in allowed_tiers and target_icd_csv:
                page.fill(s.icd10, target_icd_csv)
                written.append(WriteRiskTier.TIER_2_DIAGNOSES.value)
            if WriteRiskTier.TIER_3_CHARGES in allowed_tiers and plan.cpt_code:
                page.select_option(s.cpt, plan.cpt_code)
                written.append(WriteRiskTier.TIER_3_CHARGES.value)
            if on_after_fill_before_save is not None:
                on_after_fill_before_save(page)

            # Re-verify patient identity AND unapproved higher-tier fields IMMEDIATELY before clicking Save!
            _assert_banner_matches(page, "pre_click_save")
            _assert_no_unapproved_higher_tier_dirty("pre_click_save")
            page.click(s.save_button)
            page.wait_for_selector(s.persisted_selector, timeout=5000)
            return {
                "patient_id": patient_id,
                "encounter_id": encounter_id,
                "payload_sha256": payload_sha256,
                "tiers_written": written,
                "clinician_attestation_preserved": True,
            }

        def _reopen_verify(out: dict[str, Any], *a: Any, **kw: Any) -> bool:
            vp = browser_context.new_page()
            try:
                vp.goto(encounter_url, wait_until="networkidle")
                # Verify reopened chart belongs to the exact pinned patient & encounter!
                try:
                    _assert_banner_matches(vp, "reopened_verify")
                except WrapBlockedError:
                    return False
                if vp.locator(s.save_status).get_attribute("data-status") != "persisted":
                    return False
                if WriteRiskTier.TIER_1_UNSIGNED_AP in allowed_tiers and target_addendum:
                    if vp.locator(s.addendum).input_value() != target_addendum:
                        return False
                if WriteRiskTier.TIER_2_DIAGNOSES in allowed_tiers and target_icd_csv:
                    if vp.locator(s.icd10).input_value() != target_icd_csv:
                        return False
                if WriteRiskTier.TIER_3_CHARGES in allowed_tiers and plan.cpt_code:
                    if vp.locator(s.cpt).input_value() != plan.cpt_code:
                        return False
                return True
            finally:
                vp.close()

        wrapped = wrap(
            _perform_write,
            name=f"captured_day_write:{plan.max_risk_tier.value}",
            pinned={
                "patient_id": plan.patient_id,
                "encounter_id": plan.encounter_id,
                "patient_name": plan.patient_name,
                "dob": plan.dob,
                "payload_sha256": payload_hash,
            },
            identity_keys=("patient_id", "encounter_id", "patient_name", "dob", "payload_sha256"),
            check=_reopen_verify,
            checked_how="reopened",
            ledger=self.ledger,
            idempotent=False,  # Every fresh clinician-approved write MUST execute (prevents clear->repeat false-confirm!)
            block_uncertain_retries=True,
            return_receipt=True,
            on_block="raise",
            signing_key=self.signing_key,
            agent_id="openadapt-captured-day-pipeline",
        )

        try:
            res = wrapped(
                patient_id=live_pid,
                encounter_id=live_eid,
                patient_name=live_name,
                dob=live_dob,
                payload_sha256=payload_hash,
            )
        except WrapBlockedError as exc:
            err_code = str(getattr(exc, "code", "") or "")
            is_uncertain = "uncertain" in err_code.lower() or "ledger" in err_code.lower()
            if is_uncertain:
                self._set_reconciliation_lock(plan.encounter_id, plan.patient_id, plan.max_risk_tier.value, str(exc))
            return EncounterWriteResult(
                encounter_id=plan.encounter_id,
                patient_id=plan.patient_id,
                status="needs_reconciliation" if is_uncertain else "blocked_identity_drift",
                tiers_written=[],
                clinician_attestation_preserved=True,
                ed25519_verified=False,
                latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail=str(exc),
            )
        except Exception as exc:
            self._set_reconciliation_lock(
                plan.encounter_id, plan.patient_id, plan.max_risk_tier.value, f"Unclear save state: {exc}"
            )
            return EncounterWriteResult(
                encounter_id=plan.encounter_id,
                patient_id=plan.patient_id,
                status="needs_reconciliation",
                tiers_written=[],
                clinician_attestation_preserved=True,
                ed25519_verified=False,
                latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail=f"Unclear save state — persistently locked until reconciled: {exc}",
            )

        sig_ok = bool(verify_wrap_receipt(res.receipt, trusted_keys=[self.signing_key.public_key()]))
        outcome_val = getattr(res.receipt.outcome, "value", str(res.receipt.outcome))
        replayed = bool(getattr(res.receipt, "replayed", False))
        confirmed = outcome_val == WrapOutcome.CONFIRMED.value and sig_ok and not replayed
        if not confirmed:
            self._set_reconciliation_lock(
                plan.encounter_id,
                plan.patient_id,
                plan.max_risk_tier.value,
                f"Unconfirmed outcome: {res.receipt.checked_how}:{outcome_val}",
            )
        return EncounterWriteResult(
            encounter_id=plan.encounter_id,
            patient_id=plan.patient_id,
            status="confirmed" if confirmed else "needs_reconciliation",
            tiers_written=list(res.value.get("tiers_written", [])),
            clinician_attestation_preserved=True,
            ed25519_verified=sig_ok,
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            detail=f"{res.receipt.checked_how}:{outcome_val}",
        )
