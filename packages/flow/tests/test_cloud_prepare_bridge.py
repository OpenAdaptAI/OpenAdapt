"""Unit and mock-HTTP tests for the opt-in zero-PHI Cloud Prepare bridge."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openadapt_flow.cloud_prepare_bridge import (
    PREPARE_SIGNOFF_DOMAIN,
    CloudPrepareClient,
    PrepareReplayLedger,
    PrepareSignatureError,
    ZeroPhiViolationError,
    canonical_signoff_json,
    compute_resolution_sha256,
    form_halt_to_prepare_card,
    prepare_resolution_to_human_input,
    prepare_signer_key_id,
    prepare_signoff_message,
    signed_signoff_fields,
    verify_resolution_digest,
    verify_signed_prepare_resolution,
)
from openadapt_flow.copilot_protocol import (
    BoundDecisionStore,
    CopilotRunBinding,
    FormHaltItem,
    FormHaltKind,
    HumanDecisionAction,
    ObservedOption,
)


def _make_choice_halt(**overrides: Any) -> FormHaltItem:
    defaults: dict[str, Any] = {
        "halt_id": "halt_cov_001",
        "kind": FormHaltKind.AMBIGUOUS_OPTION_OR_TARGET,
        "screen_id": "claim_step_2",
        "control_id": "coverage_type",
        "dom_selector": "select[name='coverage_type']",
        "field_label": "Coverage Type",
        "dossier_key": "coverage_tier",
        "portal_value": "123-45-6789",
        "dossier_value": "patient@example.com",
        "message": "Multiple coverage options match the current claim.",
        "available_options": (
            ObservedOption(value="PRI", label="Primary Dental"),
            ObservedOption(value="SEC", label="Secondary COB"),
        ),
    }
    defaults.update(overrides)
    return FormHaltItem(**defaults)


def _make_typed_halt(**overrides: Any) -> FormHaltItem:
    defaults: dict[str, Any] = {
        "halt_id": "halt_auth_002",
        "kind": FormHaltKind.UNGROUNDED_REQUIRED_FIELD,
        "screen_id": "claim_step_3",
        "control_id": "preauth_number",
        "dom_selector": "input[name='preauth_code']",
        "field_label": "Pre-Authorization Code",
        "dossier_key": "preauth_code",
        "portal_value": None,
        "dossier_value": None,
        "message": "Portal requires a pre-authorization code before continuing.",
        "available_options": (),
    }
    defaults.update(overrides)
    return FormHaltItem(**defaults)


def _make_binding(run_id: str = "run_cloud_001") -> CopilotRunBinding:
    return CopilotRunBinding(
        run_id=run_id,
        session_nonce="a" * 64,
        generation=1,
        pack_digest="b" * 64,
        dossier_digest="c" * 64,
        operator_id="cloud_operator_1",
        expires_at_unix=int(time.time()) + 300,
    )


# -- real Ed25519 sign-offs ---------------------------------------------------

_TEST_KEY = Ed25519PrivateKey.from_private_bytes(bytes([7]) * 32)
_OTHER_KEY = Ed25519PrivateKey.from_private_bytes(bytes([9]) * 32)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _public_raw(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes_raw()


def _public_b64(key: Ed25519PrivateKey) -> str:
    return base64.b64encode(_public_raw(key)).decode("ascii")


def _cloud_sign(key: Ed25519PrivateKey, payload: dict[str, Any]) -> dict[str, Any]:
    """Sign *payload* the way Cloud's ``buildSignedAuditPayload`` does."""
    fields = signed_signoff_fields(payload)
    canonical = canonical_signoff_json(fields)
    return {
        **fields,
        "digest_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "signature_scheme": "ed25519+sha256",
        "signature": base64.b64encode(
            key.sign((PREPARE_SIGNOFF_DOMAIN + canonical).encode("utf-8"))
        ).decode("ascii"),
        "signer_key_id": prepare_signer_key_id(_public_raw(key)),
        "signer_public_key": _public_b64(key),
    }


def _sign_payload_with_payload_sha256(payload: dict[str, Any]) -> dict[str, Any]:
    signed = dict(payload)
    signed["payload_sha256"] = compute_resolution_sha256(signed)
    return signed


def _sign_cloud_audit_payload(payload: dict[str, Any]) -> dict[str, Any]:
    signed = dict(payload)
    digest = compute_resolution_sha256(signed)
    signed["digest_sha256"] = digest
    signed["signature_scheme"] = "ed25519+sha256"
    signed["signature_preview"] = hashlib.sha256(
        f"ed25519:{digest}".encode("utf-8")
    ).hexdigest()[:32]
    return signed


def test_choice_halt_to_prepare_card_schema():
    halt = _make_choice_halt()
    card = form_halt_to_prepare_card(
        halt,
        portal_origin="https://provider.sunlife.ca",
        card_id="prep_sunlife_001",
        staged_bindings={0: "$member_id_masked"},
        control_labels={0: "Member ID (last 4)"},
        control_selectors={0: "input[name='member_id']"},
        workflow_summary="Dental claim pre-determination (CDT D2740)",
        office_name="Oakville Dental",
        portal_name="Sun Life",
    )

    assert card["card_id"] == "prep_sunlife_001"
    assert card["portal_origin"] == "https://provider.sunlife.ca"
    assert card["staged_bindings"] == {0: "$member_id_masked"}
    assert card["control_labels"] == {
        0: "Member ID (last 4)",
        1: "Coverage Type",
    }
    assert card["control_selectors"] == {
        0: "input[name='member_id']",
        1: "select[name='coverage_type']",
    }
    assert card["commit_mode"] == "DRAFT_TO_COMMIT"
    assert card["redacted_preview"] is True
    assert card["office_name"] == "Oakville Dental"
    assert card["portal_name"] == "Sun Life"
    assert card["workflow_summary"] == "Dental claim pre-determination (CDT D2740)"
    assert card["created_at_utc"].endswith("Z")

    assert len(card["unresolved_slots"]) == 1
    slot = card["unresolved_slots"][0]
    assert slot["control_idx"] == 1
    assert slot["control_label"] == "Coverage Type"
    assert slot["reason"] == halt.message
    assert slot["input_mode"] == "choice"
    assert slot["allowed_enum_options"] == ["Primary Dental", "Secondary COB"]
    assert slot["candidate_vars"] == []
    assert slot["expected_field_type"] == "exact"
    assert slot["parameter_name"] == "coverage_tier"

    # Confirm portal_value and dossier_value were never serialized into the card.
    serialized = json.dumps(card)
    assert "123-45-6789" not in serialized
    assert "patient@example.com" not in serialized


def test_typed_halt_to_prepare_card_schema():
    halt = _make_typed_halt()
    card = form_halt_to_prepare_card(
        halt,
        portal_origin="https://apps.availity.com",
    )

    assert card["card_id"] == "prep_halt_auth_002"
    assert card["portal_origin"] == "https://apps.availity.com"
    assert card["staged_bindings"] == {}
    assert card["control_labels"] == {0: "Pre-Authorization Code"}
    assert card["control_selectors"] == {0: "input[name='preauth_code']"}
    assert card["pause_reason"] == "missing_required_field"
    assert card["pause_category"] == "Missing Info"

    assert len(card["unresolved_slots"]) == 1
    slot = card["unresolved_slots"][0]
    assert slot["control_idx"] == 0
    assert slot["input_mode"] == "typed"
    assert slot["allowed_enum_options"] == []
    assert slot["candidate_vars"] == []
    assert slot["expected_field_type"] == "exact"
    assert slot["parameter_name"] == "preauth_code"


@pytest.mark.parametrize(
    "field_overrides,extra_kwargs",
    [
        ({"message": "Conflict on SSN 123-45-6789"}, {}),
        ({"message": "Contact alice.smith@clinic.org for details"}, {}),
        ({"message": "Call (416) 555-0199 to verify"}, {}),
        ({"message": "Auth failed with Bearer secret_token_abc123456"}, {}),
        ({"message": "Key sk-live_abcdefghijklmnopqrst"}, {}),
        ({"field_label": "Patient Password"}, {}),
        ({"dossier_key": "portal_password"}, {}),
        ({"dom_selector": "input[type='password']"}, {}),
        (
            {
                "available_options": (
                    ObservedOption(value="a", label="alice@example.com"),
                )
            },
            {},
        ),
        ({}, {"workflow_summary": "Claim for 555-01-9999"}),
        ({}, {"staged_bindings": {0: "patient@example.com"}}),
    ],
)
def test_zero_phi_enforcement_rejects_raw_phi_and_secrets(
    field_overrides: dict[str, Any], extra_kwargs: dict[str, Any]
):
    halt = _make_typed_halt(**field_overrides)
    with pytest.raises((ZeroPhiViolationError, ValueError)):
        form_halt_to_prepare_card(
            halt,
            portal_origin="https://provider.sunlife.ca",
            **extra_kwargs,
        )


def test_approve_resolution_maps_option_label_to_value_and_verifies_payload_sha256():
    halt = _make_choice_halt()
    raw_resolution = _sign_payload_with_payload_sha256(
        {
            "card_id": "prep_sunlife_001",
            "action": "approve",
            "resolution": {
                "card_id": "prep_sunlife_001",
                "operator_id": "billing_lead_1",
                "slot_bindings": {"1": "Primary Dental"},
                "approve_all": False,
                "resolved_at_utc": "2026-11-28T15:10:00Z",
            },
            "merged_bindings": {"0": "$member_id_masked", "1": "Primary Dental"},
        }
    )

    decision = prepare_resolution_to_human_input(
        halt,
        raw_resolution,
        remember_as_candidate_rule=True,
    )

    assert decision.halt_id == halt.halt_id
    assert decision.action == HumanDecisionAction.PROVIDE_VALUE
    assert decision.provided_value == "PRI"
    assert decision.actor_id == "billing_lead_1"
    assert decision.mapped_dossier_key == "coverage_tier"
    assert decision.remember_as_candidate_rule is True
    assert decision.note == ""
    assert decision.idempotency_key.startswith("cloud-prepare:prep_sunlife_001:")


def test_approve_resolution_verifies_cloud_digest_sha256_and_signature_preview():
    halt = _make_typed_halt()
    audit_payload = _sign_cloud_audit_payload(
        {
            "schema_version": "prepare_signoff_v1",
            "card_id": "prep_halt_auth_002",
            "portal_origin": "https://apps.availity.com",
            "office_name": None,
            "portal_name": None,
            "commit_mode": "DRAFT_TO_COMMIT",
            "action": "approve",
            "resolution": {
                "card_id": "prep_halt_auth_002",
                "operator_id": "ops_user_2",
                "slot_bindings": {"0": "PA-2026-8841"},
                "approve_all": False,
                "resolved_at_utc": "2026-11-28T15:12:00Z",
            },
            "merged_bindings": {"0": "PA-2026-8841"},
            "zero_phi_verified": True,
            "verification_status": "verified",
        }
    )

    decision = prepare_resolution_to_human_input(halt, audit_payload)
    assert decision.action == HumanDecisionAction.PROVIDE_VALUE
    assert decision.provided_value == "PA-2026-8841"
    assert decision.actor_id == "ops_user_2"


def test_tampered_payload_sha256_raises_value_error():
    halt = _make_choice_halt()
    signed = _sign_payload_with_payload_sha256(
        {
            "card_id": "prep_sunlife_001",
            "action": "approve",
            "resolution": {
                "card_id": "prep_sunlife_001",
                "operator_id": "billing_lead_1",
                "slot_bindings": {"1": "Primary Dental"},
                "approve_all": False,
                "resolved_at_utc": "2026-11-28T15:10:00Z",
            },
        }
    )
    # Tamper with the chosen value after signing.
    signed["resolution"]["slot_bindings"]["1"] = "Secondary COB"

    with pytest.raises(ValueError, match="payload_sha256"):
        prepare_resolution_to_human_input(halt, signed)


def test_tampered_digest_sha256_raises_value_error():
    halt = _make_typed_halt()
    signed = _sign_cloud_audit_payload(
        {
            "schema_version": "prepare_signoff_v1",
            "card_id": "prep_halt_auth_002",
            "portal_origin": "https://apps.availity.com",
            "office_name": None,
            "portal_name": None,
            "commit_mode": "DRAFT_TO_COMMIT",
            "action": "approve",
            "resolution": {
                "card_id": "prep_halt_auth_002",
                "operator_id": "ops_user_2",
                "slot_bindings": {"0": "PA-2026-8841"},
                "approve_all": False,
                "resolved_at_utc": "2026-11-28T15:12:00Z",
            },
            "merged_bindings": {"0": "PA-2026-8841"},
            "zero_phi_verified": True,
        }
    )
    signed["merged_bindings"]["0"] = "PA-9999-TAMPERED"

    with pytest.raises(ValueError, match="digest_sha256"):
        prepare_resolution_to_human_input(halt, signed)


def test_reject_resolution_maps_to_abort_run():
    halt = _make_choice_halt()
    rejected = _sign_payload_with_payload_sha256(
        {
            "card_id": "prep_sunlife_001",
            "action": "reject",
            "rejection_reason": "Policy forbids secondary override",
            "resolution": {
                "card_id": "prep_sunlife_001",
                "operator_id": "clinical_lead",
                "slot_bindings": {},
                "approve_all": False,
                "resolved_at_utc": "2026-11-28T15:15:00Z",
                "rejection_reason": "Policy forbids secondary override",
            },
        }
    )

    decision = prepare_resolution_to_human_input(halt, rejected)
    assert decision.halt_id == halt.halt_id
    assert decision.action == HumanDecisionAction.ABORT_RUN
    assert decision.provided_value is None
    assert decision.actor_id == "clinical_lead"
    assert decision.note == "Policy forbids secondary override"


def test_end_to_end_mock_http_server_and_bound_decision_store_claim(tmp_path: Path):
    state: dict[str, Any] = {
        "enqueued_requests": [],
        "poll_count": 0,
        "auth_headers": [],
        "resolution_ready_after": 2,
    }

    class _MockPrepareHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_POST(self) -> None:
            if self.path != "/api/prepare":
                self._send_json(404, {"error": "not_found"})
                return
            state["auth_headers"].append(self.headers.get("Authorization"))
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            payload = json.loads(raw)
            state["enqueued_requests"].append(payload)
            self._send_json(201, {"accepted": True, "card": payload["card"]})

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/api/prepare":
                self._send_json(404, {"error": "not_found"})
                return
            state["auth_headers"].append(self.headers.get("Authorization"))
            params = urllib.parse.parse_qs(parsed.query)
            card_id = params.get("card_id", [""])[0]
            state["poll_count"] += 1

            if state["poll_count"] < state["resolution_ready_after"]:
                self._send_json(200, {"cards": [], "resolutions": []})
                return

            enqueued_card = state["enqueued_requests"][0]["card"]
            signed_resolution = _cloud_sign(
                _TEST_KEY,
                {
                    "schema_version": "prepare_signoff_v1",
                    "card_id": card_id,
                    "portal_origin": "https://provider.sunlife.ca",
                    "office_name": None,
                    "portal_name": None,
                    "commit_mode": "DRAFT_TO_COMMIT",
                    "org_id": "org_e2e",
                    "resolved_by_role": "admin",
                    "card_created_at_utc": enqueued_card["created_at_utc"],
                    "issued_at_utc": _iso(_now()),
                    "expires_at_utc": _iso(_now() + timedelta(hours=1)),
                    "action": "approve",
                    "resolution": {
                        "card_id": card_id,
                        "operator_id": "cloud_operator_1",
                        "slot_bindings": {"1": "Secondary COB"},
                        "approve_all": False,
                        "resolved_at_utc": "2026-11-28T15:20:00Z",
                    },
                    "merged_bindings": {
                        "0": "$member_id_masked",
                        "1": "Secondary COB",
                    },
                    "zero_phi_verified": True,
                },
            )
            state["signed_resolution"] = signed_resolution
            self._send_json(
                200,
                {"cards": [], "resolutions": [signed_resolution]},
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockPrepareHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        client = CloudPrepareClient(
            f"http://127.0.0.1:{port}",
            api_token="oa_test_token_123",
            request_timeout_seconds=5.0,
        )
        halt = _make_choice_halt()
        binding = _make_binding()
        store = BoundDecisionStore(tmp_path / "copilot_session")

        decision = client.resolve_halt_via_cloud(
            halt,
            portal_origin="https://provider.sunlife.ca",
            card_id="prep_e2e_001",
            staged_bindings={0: "$member_id_masked"},
            control_labels={0: "Member ID"},
            timeout_seconds=5.0,
            poll_interval_seconds=0.05,
            binding=binding,
            store=store,
            trusted_public_keys=[_public_b64(_TEST_KEY)],
            expected_org_id="org_e2e",
        )

        assert decision.action == HumanDecisionAction.PROVIDE_VALUE
        assert decision.provided_value == "SEC"
        assert decision.actor_id == "cloud_operator_1"
        assert decision.actor_role == "operator"

        # Verify wire requests and Bearer auth header.
        assert len(state["enqueued_requests"]) == 1
        enq = state["enqueued_requests"][0]
        assert enq["type"] == "enqueue"
        assert enq["card"]["card_id"] == "prep_e2e_001"
        assert state["poll_count"] == 2
        assert all(h == "Bearer oa_test_token_123" for h in state["auth_headers"])

        # Verify BoundDecisionStore persisted and claims the decision once.
        claimed = store.claim(binding, lambda: None)
        assert claimed is not None
        assert claimed.binding == binding
        assert claimed.decision == decision
        assert store.claim(binding, lambda: None) is None
    finally:
        server.shutdown()
        server.server_close()


def test_poll_resolution_timeout():
    class _PendingOnlyHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            encoded = json.dumps({"cards": [], "resolutions": []}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _PendingOnlyHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        client = CloudPrepareClient(f"http://127.0.0.1:{port}")
        with pytest.raises(TimeoutError, match="prep_timeout_001"):
            client.poll_resolution(
                "prep_timeout_001",
                timeout_seconds=0.15,
                poll_interval_seconds=0.05,
            )
    finally:
        server.shutdown()
        server.server_close()


# -- signed sign-off verification (vectors produced by Cloud's own code) -------

_VECTOR_FILE = (
    Path(__file__).parent / "fixtures" / "cloud_prepare_signoff" / "vectors.json"
)
_VECTORS = json.loads(_VECTOR_FILE.read_text(encoding="utf-8"))
_BY_NAME = {v["name"]: v for v in _VECTORS["vectors"]}
_KEY_A = _VECTORS["keys"]["a"]
_KEY_B = _VECTORS["keys"]["b"]
_VECTOR_NOW = datetime(2026, 12, 15, 11, 0, 0, tzinfo=timezone.utc)
_SIGNED_AND_PORTABLE = [
    name
    for name, v in _BY_NAME.items()
    if "signature" in v["payload"] and name != "approve_signed_locale_ordered_keys"
]


def _vector(name: str) -> dict[str, Any]:
    return copy.deepcopy(_BY_NAME[name]["payload"])


def _verify(payload: dict[str, Any], **overrides: Any):
    options: dict[str, Any] = {
        "trusted_public_keys": [_KEY_A["public_key_b64"]],
        "expected_card_id": payload.get("card_id", ""),
        "expected_org_id": "org_vector_1",
        "now": _VECTOR_NOW,
    }
    options.update(overrides)
    return verify_signed_prepare_resolution(payload, **options)


def _refusal(payload: dict[str, Any], **overrides: Any) -> str:
    with pytest.raises(PrepareSignatureError) as caught:
        _verify(payload, **overrides)
    return caught.value.code


def _vector_halt() -> FormHaltItem:
    return _make_choice_halt(
        control_id="3",
        available_options=(
            ObservedOption(value="PRI", label="Primary"),
            ObservedOption(value="SEC", label="Secondary"),
        ),
    )


def test_vectors_come_from_cloud_and_cloud_accepted_them():
    assert _VECTORS["schema"] == "openadapt.cloud-prepare-signoff-vectors/v1"
    assert len(_VECTORS["generated_from"]["commit"]) == 40
    assert _VECTORS["domain"] == PREPARE_SIGNOFF_DOMAIN
    assert PREPARE_SIGNOFF_DOMAIN.endswith("\x00")
    for name, vector in _BY_NAME.items():
        expected = (
            "verified_digest_only"
            if name == "approve_digest_only"
            else "verified_signature"
        )
        assert vector["cloud_status"] == expected


@pytest.mark.parametrize("case", _VECTORS["canonical_cases"])
def test_canonical_json_matches_cloud_canonical_json_byte_for_byte(case):
    assert canonical_signoff_json(case["value"]) == case["canonical"]


def test_key_id_matches_cloud_derivation():
    for key in (_KEY_A, _KEY_B):
        raw = base64.b64decode(key["public_key_b64"])
        assert prepare_signer_key_id(raw) == key["key_id"]


@pytest.mark.parametrize(
    "name", [n for n in _BY_NAME if n != "approve_signed_locale_ordered_keys"]
)
def test_digest_matches_cloud_digest_and_ignores_signature_fields(name):
    payload = _vector(name)
    assert compute_resolution_sha256(payload) == payload["digest_sha256"]
    # The signed set leaves out exactly the fields Cloud adds after signing.
    fields = signed_signoff_fields(payload)
    for added in (
        "digest_sha256",
        "signature_scheme",
        "signature",
        "signer_key_id",
        "signer_public_key",
        "signature_preview",
    ):
        assert added not in fields
    assert fields["office_name"] == payload["office_name"]  # null is signed as null


@pytest.mark.parametrize("name", _SIGNED_AND_PORTABLE)
def test_cloud_signature_verifies_over_the_python_message(name):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    payload = _vector(name)
    public = Ed25519PublicKey.from_public_bytes(
        base64.b64decode(payload["signer_public_key"])
    )
    # Raises InvalidSignature unless the bytes are exactly what Cloud signed.
    public.verify(
        base64.b64decode(payload["signature"]), prepare_signoff_message(payload)
    )


def test_valid_signed_approval_is_authority():
    payload = _vector("approve_signed")
    verified = _verify(payload)
    assert verified.action == "approve"
    assert verified.card_id == "prep_vector_001"
    assert verified.org_id == "org_vector_1"
    assert verified.resolved_by_role == "admin"
    assert verified.key_id == _KEY_A["key_id"]
    assert verified.digest_sha256 == payload["digest_sha256"]
    assert verified.approval_id == f"{_KEY_A['key_id']}:{payload['digest_sha256']}"
    assert "signature" not in verified.fields

    decision = prepare_resolution_to_human_input(
        _vector_halt(),
        payload,
        require_signature=True,
        trusted_public_keys={_KEY_A["key_id"]: _KEY_A["public_key_b64"]},
        expected_card_id="prep_vector_001",
        expected_org_id="org_vector_1",
        now=_VECTOR_NOW,
    )
    assert decision.action == HumanDecisionAction.PROVIDE_VALUE
    assert decision.provided_value == "PRI"
    assert decision.actor_id == "reviewer_7"
    assert decision.actor_role == "operator"


def test_valid_signed_rejection_and_non_ascii_approval_verify():
    assert _verify(_vector("reject_signed")).action == "reject"
    verified = _verify(_vector("approve_signed_non_ascii"))
    assert verified.resolved_by_role == "owner"
    assert verified.fields["office_name"] == "Clinique Montréal"


def _set(path: tuple[str, ...], value: Any):
    def edit(payload: dict[str, Any]) -> None:
        target = payload
        for part in path[:-1]:
            target = target[part]
        target[path[-1]] = value

    return edit


@pytest.mark.parametrize(
    "edit",
    [
        _set(("action",), "reject"),
        _set(("card_id",), "prep_vector_999"),
        _set(("portal_origin",), "https://evil.example.test"),
        _set(("office_name",), "Other Office"),
        _set(("commit_mode",), "COMMIT_NOW"),
        _set(("merged_bindings", "3"), "Secondary"),
        _set(("merged_bindings", "11"), "$extra_field"),
        _set(("resolution", "slot_bindings", "3"), "Secondary"),
        _set(("resolution", "operator_id"), "someone_else"),
        _set(("resolution", "approve_all"), True),
        _set(("zero_phi_verified",), False),
        _set(("org_id",), "org_other"),
        _set(("resolved_by_role",), "owner"),
        _set(("card_created_at_utc",), "2026-12-15T09:30:00Z"),
        _set(("issued_at_utc",), "2026-12-15T10:30:00.000Z"),
        _set(("expires_at_utc",), "2027-12-16T10:00:00.000Z"),
        _set(("receipt_ref",), "receipt_attached_later"),
        _set(("prose_text",), "attached text"),
        _set(("note",), "added note"),
    ],
)
def test_any_changed_or_added_signed_field_is_refused(edit):
    payload = _vector("approve_signed")
    edit(payload)
    # The edit breaks the recorded digest.
    assert _refusal(payload, expected_card_id="prep_vector_001") == "digest_mismatch"
    # Recomputing the digest, as an attacker can, still leaves a bad signature.
    payload["digest_sha256"] = compute_resolution_sha256(payload)
    code = _refusal(
        payload,
        expected_card_id=payload["card_id"],
        expected_org_id=payload["org_id"],
    )
    assert code == "bad_signature"


def test_unsigned_extra_field_is_never_read():
    payload = _vector("approve_signed")
    # Fields beside the signed set: the old converter read these.
    payload["slot_bindings"] = {"3": "Secondary"}
    payload["operator_id"] = "intruder"
    decision = prepare_resolution_to_human_input(
        _vector_halt(),
        payload,
        require_signature=True,
        trusted_public_keys=[_KEY_A["public_key_b64"]],
        expected_card_id="prep_vector_001",
        expected_org_id="org_vector_1",
        now=_VECTOR_NOW,
    )
    assert decision.provided_value == "PRI"
    assert decision.actor_id == "reviewer_7"


def test_tampered_signature_bytes_are_refused():
    payload = _vector("approve_signed")
    raw = bytearray(base64.b64decode(payload["signature"]))
    raw[5] ^= 0x01
    payload["signature"] = base64.b64encode(bytes(raw)).decode("ascii")
    assert _refusal(payload) == "bad_signature"
    payload["signature"] = "not base64!"
    assert _refusal(payload) == "malformed_signature"
    payload["signature"] = base64.b64encode(b"short").decode("ascii")
    assert _refusal(payload) == "malformed_signature"


def test_signature_from_another_message_domain_is_refused():
    fields = signed_signoff_fields(_vector("approve_signed"))
    canonical = canonical_signoff_json(fields)
    payload = _cloud_sign(_TEST_KEY, fields)
    # Same key, same JSON, but signed without the sign-off domain prefix.
    payload["signature"] = base64.b64encode(
        _TEST_KEY.sign(canonical.encode("utf-8"))
    ).decode("ascii")
    code = _refusal(payload, trusted_public_keys=[_public_b64(_TEST_KEY)])
    assert code == "bad_signature"


def test_expired_future_dated_and_overlong_approvals_are_refused():
    payload = _vector("approve_signed")
    expires = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    assert _verify(payload, now=expires - timedelta(seconds=1)).action == "approve"
    assert _refusal(payload, now=expires) == "expired"
    assert _refusal(payload, now=expires + timedelta(days=30)) == "expired"
    early = datetime(2026, 12, 15, 9, 0, 0, tzinfo=timezone.utc)
    assert _refusal(payload, now=early) == "not_yet_valid"

    def signed(**changes: Any) -> dict[str, Any]:
        return _cloud_sign(
            _TEST_KEY, {**signed_signoff_fields(_vector("approve_signed")), **changes}
        )

    trust = {"trusted_public_keys": [_public_b64(_TEST_KEY)]}
    overlong = signed(expires_at_utc="2027-12-15T10:00:00.000Z")
    assert _refusal(overlong, **trust) == "invalid_lifetime"
    backwards = signed(expires_at_utc="2026-12-15T09:59:59.000Z")
    assert _refusal(backwards, **trust) == "invalid_lifetime"
    for missing in ("expires_at_utc", "issued_at_utc"):
        assert _refusal(signed(**{missing: ""}), **trust) == "missing_expiry"
    naive = signed(expires_at_utc="2026-12-16T10:00:00")
    assert _refusal(naive, **trust) == "missing_expiry"


def test_replayed_approval_is_refused_once_used(tmp_path: Path):
    payload = _vector("approve_signed")
    ledger = PrepareReplayLedger()
    assert _verify(payload, replay_ledger=ledger).action == "approve"
    assert _refusal(payload, replay_ledger=ledger) == "replayed"
    assert _refusal(copy.deepcopy(payload), replay_ledger=ledger) == "replayed"

    # A file-backed ledger remembers across instances (restart, other process).
    first = PrepareReplayLedger(tmp_path / "used")
    assert _verify(payload, replay_ledger=first).action == "approve"
    second = PrepareReplayLedger(tmp_path / "used")
    assert _refusal(payload, replay_ledger=second) == "replayed"
    # A different approval is still usable.
    assert _verify(_vector("reject_signed"), replay_ledger=second).action == "reject"


def test_refused_approval_does_not_use_up_the_real_one():
    payload = _vector("approve_signed")
    ledger = PrepareReplayLedger()
    assert _refusal(payload, replay_ledger=ledger, expected_org_id="org_x") == (
        "org_mismatch"
    )
    assert _verify(payload, replay_ledger=ledger).action == "approve"


def test_unknown_key_is_refused_even_when_the_payload_embeds_it():
    # An attacker signs with their own key and embeds that key and its id.
    forged = _cloud_sign(_OTHER_KEY, signed_signoff_fields(_vector("approve_signed")))
    assert _refusal(forged) == "untrusted_key"
    # Naming the trusted key id while signing with another key fails too.
    forged["signer_key_id"] = _KEY_A["key_id"]
    assert _refusal(forged) == "untrusted_key"
    forged["signer_public_key"] = _KEY_A["public_key_b64"]
    assert _refusal(forged) == "bad_signature"
    # No trusted keys at all: nothing can be authority.
    assert _refusal(_vector("approve_signed"), trusted_public_keys=[]) == (
        "no_trusted_keys"
    )
    assert _refusal(_vector("approve_signed"), trusted_public_keys=None) == (
        "no_trusted_keys"
    )


def test_rotated_keys_are_trusted_only_when_listed():
    rotated = _vector("approve_signed_rotated_key")
    both = [_KEY_A["public_key_b64"], _KEY_B["public_key_b64"]]
    assert _verify(rotated, trusted_public_keys=both).key_id == _KEY_B["key_id"]
    # Before the new key is trusted, its sign-offs are refused.
    assert _refusal(rotated, trusted_public_keys=[_KEY_A["public_key_b64"]]) == (
        "untrusted_key"
    )
    # After the old key is retired, its sign-offs are refused.
    old = _vector("approve_signed")
    assert _refusal(old, trusted_public_keys=[_KEY_B["public_key_b64"]]) == (
        "untrusted_key"
    )
    # key_id narrows trust to one key even when both are listed.
    assert _refusal(old, trusted_public_keys=both, key_id=_KEY_B["key_id"]) == (
        "untrusted_key"
    )
    assert _verify(old, trusted_public_keys=both, key_id=_KEY_A["key_id"])
    with pytest.raises(ValueError, match="not derived"):
        _verify(old, trusted_public_keys={"prepare-ed25519-wrong": both[0]})


def test_wrong_card_org_role_or_missing_binding_is_refused():
    payload = _vector("approve_signed")
    assert _refusal(payload, expected_card_id="prep_other") == "card_mismatch"
    assert _refusal(payload, expected_org_id="org_other") == "org_mismatch"
    assert _refusal(payload, allowed_roles=("owner",)) == "role_not_allowed"
    assert _refusal(payload, allowed_roles=()) == "role_not_allowed"
    assert _refusal(payload, expected_card_id="") == "missing_expectation"
    assert _refusal(payload, expected_card_created_at_utc="2026-12-15T09:00:01Z") == (
        "card_mismatch"
    )
    assert _verify(payload, expected_card_created_at_utc="2026-12-15T09:00:00.000Z")
    assert _refusal(payload, expected_portal_origin="https://other.example.test") == (
        "card_mismatch"
    )
    # A member's rejection is refused where only owners and admins may decide.
    member = _vector("reject_signed")
    assert _refusal(member, allowed_roles=("owner", "admin")) == "role_not_allowed"
    # A signature that binds no organization or role is not authority.
    assert _refusal(_vector("approve_signed_no_org")) == "org_mismatch"
    # A role outside the known set is refused even if the caller lists it.
    odd = _cloud_sign(
        _TEST_KEY,
        {**signed_signoff_fields(payload), "resolved_by_role": "superuser"},
    )
    code = _refusal(
        odd,
        trusted_public_keys=[_public_b64(_TEST_KEY)],
        allowed_roles=("superuser",),
    )
    assert code == "role_not_allowed"
    # The nested resolution must name the same card.
    nested = signed_signoff_fields(payload)
    nested["resolution"] = {**nested["resolution"], "card_id": "prep_other"}
    resigned = _cloud_sign(_TEST_KEY, nested)
    assert _refusal(resigned, trusted_public_keys=[_public_b64(_TEST_KEY)]) == (
        "card_mismatch"
    )


def test_unsigned_and_digest_only_resolutions_are_refused_when_signature_required():
    halt = _vector_halt()
    digest_only = _vector("approve_digest_only")
    assert _refusal(digest_only) == "unsigned"
    with pytest.raises(PrepareSignatureError, match="unsigned"):
        prepare_resolution_to_human_input(
            halt,
            digest_only,
            require_signature=True,
            trusted_public_keys=[_KEY_A["public_key_b64"]],
            expected_card_id="prep_vector_005",
            expected_org_id="org_vector_1",
            now=_VECTOR_NOW,
        )
    # require_signature with no trusted key refuses even a correctly signed one.
    with pytest.raises(PrepareSignatureError, match="no_trusted_keys"):
        prepare_resolution_to_human_input(
            halt, _vector("approve_signed"), require_signature=True
        )
    # The older preview field is a hash of the digest, not a signature.
    preview = _sign_cloud_audit_payload(signed_signoff_fields(digest_only))
    assert _refusal(preview) == "unsigned"
    # A legacy payload_sha256 record is not a sign-off at all.
    legacy = _sign_payload_with_payload_sha256(
        {"card_id": "prep_vector_005", "action": "approve", "resolution": {}}
    )
    assert _refusal(legacy) == "unsupported_schema"
    # Stripping the signature from a signed approval does not downgrade it.
    stripped = _vector("approve_signed")
    for name in ("signature", "signer_key_id", "signer_public_key"):
        del stripped[name]
    stripped["signature_scheme"] = "sha256-digest-only"
    assert _refusal(stripped) == "unsigned"


def test_digest_only_record_stays_informational_and_is_not_operator_authority():
    digest_only = _vector("approve_digest_only")
    assert verify_resolution_digest(digest_only) == digest_only["digest_sha256"]
    decision = prepare_resolution_to_human_input(_vector_halt(), digest_only)
    assert decision.provided_value == "PRI"
    assert decision.actor_role == "unverified_cloud_record"
    # A signed record read without verification is informational too.
    unchecked = prepare_resolution_to_human_input(
        _vector_halt(), _vector("approve_signed")
    )
    assert unchecked.actor_role == "unverified_cloud_record"


def test_locale_ordered_keys_fail_closed_with_a_specific_reason():
    payload = _vector("approve_signed_locale_ordered_keys")
    probe = _VECTORS["locale_order_probe"]
    # Cloud's locale sort and a code-point sort disagree on these keys.
    assert probe["locale_compare"] != sorted(probe["keys"])
    assert _refusal(payload) == "non_portable_key_order"
    # Signed over code-point order, the same content verifies.
    resigned = _cloud_sign(_TEST_KEY, signed_signoff_fields(payload))
    assert _verify(resigned, trusted_public_keys=[_public_b64(_TEST_KEY)])


@pytest.mark.parametrize(
    "value",
    [{"a": 1.5}, {"a": 1.0}, {1: "a"}, {"a": 2**53}, {"a": "\ud800"}, {"a": b"x"}],
)
def test_values_with_no_portable_encoding_are_refused(value):
    with pytest.raises(PrepareSignatureError, match="non_portable_value"):
        canonical_signoff_json(value)


def test_refusal_messages_never_quote_payload_values():
    payload = _vector("approve_signed")
    payload["merged_bindings"]["3"] = "SENSITIVE-VALUE-123"
    with pytest.raises(PrepareSignatureError) as caught:
        _verify(payload)
    assert "SENSITIVE-VALUE-123" not in str(caught.value)


def test_storing_a_decision_requires_trusted_keys_before_anything_is_sent(
    tmp_path: Path,
):
    client = CloudPrepareClient("http://127.0.0.1:9", request_timeout_seconds=0.2)
    store = BoundDecisionStore(tmp_path / "copilot_session")
    # No network call is attempted: the refusal comes first.
    with pytest.raises(PrepareSignatureError, match="no_trusted_keys"):
        client.resolve_halt_via_cloud(
            _make_choice_halt(),
            portal_origin="https://provider.sunlife.ca",
            binding=_make_binding(),
            store=store,
        )
    with pytest.raises(PrepareSignatureError, match="missing_expectation"):
        client.resolve_halt_via_cloud(
            _make_choice_halt(),
            portal_origin="https://provider.sunlife.ca",
            binding=_make_binding(),
            store=store,
            trusted_public_keys=[_public_b64(_TEST_KEY)],
        )
    with pytest.raises(PrepareSignatureError, match="no_trusted_keys"):
        client.resolve_halt_via_cloud(
            _make_choice_halt(),
            portal_origin="https://provider.sunlife.ca",
            require_signature=True,
        )


class _OneResolutionServer:
    """Serves one fixed resolution for any polled card."""

    def __init__(self, build: Any) -> None:
        outer = self
        self.cards: list[dict[str, Any]] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send(self, body: dict[str, Any]) -> None:
                encoded = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                outer.cards.append(json.loads(self.rfile.read(length))["card"])
                self._send({"accepted": True})

            def do_GET(self) -> None:
                self._send({"resolutions": [build(outer.cards[-1])]})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _signoff_for(card: dict[str, Any], **changes: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "schema_version": "prepare_signoff_v1",
        "card_id": card["card_id"],
        "portal_origin": card["portal_origin"],
        "office_name": None,
        "portal_name": None,
        "commit_mode": "DRAFT_TO_COMMIT",
        "action": "approve",
        "resolution": {
            "card_id": card["card_id"],
            "operator_id": "cloud_operator_1",
            "slot_bindings": {"1": "Secondary COB"},
            "approve_all": False,
            "resolved_at_utc": _iso(_now()),
        },
        "merged_bindings": {"1": "Secondary COB"},
        "zero_phi_verified": True,
        "org_id": "org_e2e",
        "resolved_by_role": "admin",
        "card_created_at_utc": card["created_at_utc"],
        "issued_at_utc": _iso(_now()),
        "expires_at_utc": _iso(_now() + timedelta(hours=1)),
    }
    fields.update(changes)
    return fields


@pytest.mark.parametrize(
    "build, code",
    [
        (
            lambda card: {
                **_signoff_for(card),
                "digest_sha256": compute_resolution_sha256(_signoff_for(card)),
                "signature_scheme": "sha256-digest-only",
            },
            "unsigned",
        ),
        (lambda card: _cloud_sign(_OTHER_KEY, _signoff_for(card)), "untrusted_key"),
        (
            lambda card: _cloud_sign(_TEST_KEY, _signoff_for(card, org_id="org_x")),
            "org_mismatch",
        ),
        (
            lambda card: _cloud_sign(
                _TEST_KEY,
                _signoff_for(card, card_created_at_utc="2020-01-01T00:00:00Z"),
            ),
            "card_mismatch",
        ),
    ],
)
def test_resolution_that_is_not_authority_is_never_stored(tmp_path, build, code):
    server = _OneResolutionServer(build)
    try:
        client = CloudPrepareClient(server.url, request_timeout_seconds=5.0)
        binding = _make_binding()
        store = BoundDecisionStore(tmp_path / "copilot_session")
        with pytest.raises(PrepareSignatureError) as caught:
            client.resolve_halt_via_cloud(
                _make_choice_halt(),
                portal_origin="https://provider.sunlife.ca",
                card_id="prep_refused_001",
                timeout_seconds=5.0,
                poll_interval_seconds=0.05,
                binding=binding,
                store=store,
                trusted_public_keys=[_public_b64(_TEST_KEY)],
                expected_org_id="org_e2e",
            )
        assert caught.value.code == code
        assert store.claim(binding, lambda: None) is None
    finally:
        server.close()


def test_same_signed_resolution_served_twice_is_stored_once(tmp_path: Path):
    issued: list[dict[str, Any]] = []

    def build(card: dict[str, Any]) -> dict[str, Any]:
        if not issued:
            issued.append(_cloud_sign(_TEST_KEY, _signoff_for(card)))
        return issued[0]

    server = _OneResolutionServer(build)
    try:
        client = CloudPrepareClient(server.url, request_timeout_seconds=5.0)
        ledger = PrepareReplayLedger(tmp_path / "used")
        halt = _make_choice_halt()

        def run() -> Any:
            card = form_halt_to_prepare_card(
                halt,
                portal_origin="https://provider.sunlife.ca",
                card_id="prep_once_001",
            )
            server.cards.append(card)
            return prepare_resolution_to_human_input(
                halt,
                client.poll_resolution("prep_once_001", timeout_seconds=5.0),
                require_signature=True,
                trusted_public_keys=[_public_b64(_TEST_KEY)],
                expected_card_id="prep_once_001",
                expected_org_id="org_e2e",
                replay_ledger=ledger,
            )

        assert run().provided_value == "SEC"
        with pytest.raises(PrepareSignatureError, match="replayed"):
            run()
    finally:
        server.close()
