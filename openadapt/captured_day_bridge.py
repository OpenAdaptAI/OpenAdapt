"""Production HTTP bridge connecting OpenAdapt clinical capture/write-back to an upstream review service.

Exposes ``CapturedDayAgentBridge``, a thin fail-closed ``httpx`` client for any
clinical review service implementing the ``/api/captured-day`` contract:
- ``GET  /api/captured-day/approval-public-key``
- ``POST /api/captured-day``
- ``GET  /api/captured-day/{day_id}/worklist``
- ``GET  /api/captured-day/{day_id}/encounters/{encounter_id}/enhance-ap-context``

All write-plan approvals returned by the upstream service MUST be verified
against a trusted Ed25519 public key via ``ApprovedWritePlan.from_signed_approval``
before any UI mutation is attempted.
"""

from __future__ import annotations

import base64
import enum
from typing import Any, Callable

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from playwright.sync_api import BrowserContext, Page

from openadapt.captured_day import CapturedDayBundle
from openadapt.captured_day_pipeline import (
    ApprovedWritePlan,
    CapturedDayPipeline,
    EncounterWriteResult,
)
from openadapt.wrap_sdk import WrapBlockedError

__all__ = ["CapturedDayAgentBridge"]


def _json_safe(obj: Any) -> Any:
    """Recursively convert Enum instances into plain JSON-serializable primitives."""
    if isinstance(obj, enum.Enum):
        return obj.value
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, tuple):
        return [_json_safe(v) for v in obj]
    return obj


class CapturedDayAgentBridge:
    """Production HTTP client bridging OpenAdapt pipelines to a `/api/captured-day` review service."""

    def __init__(
        self,
        base_url: str,
        *,
        bearer_token: str,
        timeout: float = 30.0,
        client: httpx.Client | None = None,
    ) -> None:
        cleaned_url = base_url.strip().rstrip("/")
        if not cleaned_url:
            raise ValueError("base_url must be non-empty")
        token = bearer_token.strip()
        if not token:
            raise ValueError("bearer_token must be non-empty")
        self.base_url = cleaned_url
        self._bearer_token = token
        self._owns_client = client is None
        self._client = (
            client
            if client is not None
            else httpx.Client(
                base_url=self.base_url,
                headers={"Authorization": f"Bearer {self._bearer_token}"},
                timeout=timeout,
                trust_env=False,
            )
        )

    def __enter__(self) -> "CapturedDayAgentBridge":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._bearer_token}"}

    def fetch_approval_public_key(self) -> Ed25519PublicKey:
        """Fetch and parse the upstream service's raw Ed25519 approval public key."""
        resp = self._client.get("/api/captured-day/approval-public-key", headers=self._headers())
        resp.raise_for_status()
        payload = resp.json()
        key_b64 = str(payload.get("ed25519_public_key_b64") or "").strip()
        if not key_b64:
            raise WrapBlockedError(
                "Upstream service returned empty ed25519_public_key_b64",
                code="missing_approval_public_key",
            )
        try:
            raw_key = base64.b64decode(key_b64)
            return Ed25519PublicKey.from_public_bytes(raw_key)
        except Exception as exc:
            raise WrapBlockedError(
                f"Invalid Ed25519 approval public key from upstream service: {exc}",
                code="invalid_approval_public_key",
            ) from exc

    def push_captured_day(self, bundle: CapturedDayBundle) -> dict[str, Any]:
        """Push a captured day bundle to `POST /api/captured-day`."""
        resp = self._client.post(
            "/api/captured-day",
            json=_json_safe(bundle.to_dict()),
            headers=self._headers(),
        )
        resp.raise_for_status()
        return dict(resp.json())

    def get_worklist(self, day_id: str) -> dict[str, Any]:
        """Fetch the projected worklist from `GET /api/captured-day/{day_id}/worklist`."""
        resp = self._client.get(
            f"/api/captured-day/{day_id}/worklist",
            headers=self._headers(),
        )
        resp.raise_for_status()
        return dict(resp.json())

    def get_enhance_ap_context(self, day_id: str, encounter_id: str) -> dict[str, Any]:
        """Fetch provenance-gated A/P context for a specific encounter."""
        resp = self._client.get(
            f"/api/captured-day/{day_id}/encounters/{encounter_id}/enhance-ap-context",
            headers=self._headers(),
        )
        resp.raise_for_status()
        return dict(resp.json())

    @staticmethod
    def verify_signed_write_plan(
        raw_plan: dict[str, Any],
        *,
        trusted_public_key: Ed25519PublicKey,
        now_ts: float | None = None,
    ) -> ApprovedWritePlan:
        """Verify an Ed25519-signed write plan from an upstream review service."""
        return ApprovedWritePlan.from_signed_approval(
            raw_plan,
            trusted_public_key=trusted_public_key,
            now_ts=now_ts,
        )

    @staticmethod
    def execute_signed_write_plan(
        pipeline: CapturedDayPipeline,
        *,
        browser_context: BrowserContext,
        page: Page,
        encounter_url: str,
        signed_plan_payload: dict[str, Any],
        trusted_public_key: Ed25519PublicKey,
        merge_mode: str = "append",
        on_after_fill_before_save: Callable[[Page], None] | None = None,
        now_ts: float | None = None,
    ) -> EncounterWriteResult:
        """Verify an upstream signed write plan and execute it through `CapturedDayPipeline`."""
        plan = CapturedDayAgentBridge.verify_signed_write_plan(
            signed_plan_payload,
            trusted_public_key=trusted_public_key,
            now_ts=now_ts,
        )
        return pipeline.execute_approved_write(
            browser_context=browser_context,
            page=page,
            encounter_url=encounter_url,
            plan=plan,
            merge_mode=merge_mode,
            on_after_fill_before_save=on_after_fill_before_save,
        )
