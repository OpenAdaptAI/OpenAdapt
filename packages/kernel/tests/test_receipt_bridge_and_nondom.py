"""Tests for the unified DSSE record/run/v1 receipt bridge and non-DOM pixel backend adapter."""

from __future__ import annotations

import base64
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openadapt_kernel import (
    DSSE_PAYLOAD_TYPE_RECORD_RUN_V1,
    IN_TOTO_STATEMENT_TYPE,
    RECORD_RUN_V1_PREDICATE_TYPE,
    GroundedPoint,
    NonDomKernelExecutor,
    NonDomStep,
    ObligationLedger,
    PixelSurfaceBackend,
    PortalPack,
    PrepareCard,
    PrepareResolution,
    ReadBackProof,
    UnresolvedSlot,
    dsse_key_id,
    dsse_pae,
    generate_ephemeral_ed25519_keypair,
    kernel_receipt_to_dsse_record,
    mint_receipt,
    verify_receipt,
    verify_unified_dsse_receipt,
)


def _import_openadapt_types_receipt() -> Optional[Any]:
    """Import ``openadapt_types.receipt`` when pydantic/openadapt-types are available."""
    types_pkg = Path(__file__).resolve().parents[2] / "types"
    if types_pkg.is_dir() and str(types_pkg) not in sys.path:
        sys.path.insert(0, str(types_pkg))
    try:
        from openadapt_types import receipt as types_receipt
    except ImportError:
        return None
    return types_receipt


def _build_verified_kernel_receipt(
    priv_pem: bytes,
    *,
    include_plaintext_values: bool = False,
    channel: str = "fresh_reload",
) -> Dict[str, Any]:
    ledger = ObligationLedger(episode_id="ep-bridge-001")
    ledger.add_obligation(
        "primary_commit",
        "Submit claim record",
        target_system="https://claims.example.test/submit",
    )
    proof = ReadBackProof(
        channel=channel,  # type: ignore[arg-type]
        url_or_locator="https://claims.example.test/records/CLM-8821",
        cited_substrings=["CLM-8821", "425.00"],
        external_ref="CONF-9910",
    )
    ledger.mark_committed("primary_commit", proof)
    decision = ledger.finalize("done")
    assert decision.outcome == "VERIFIED"
    return mint_receipt(
        ledger,
        "claims-submit-v1",
        priv_pem,
        include_plaintext_values=include_plaintext_values,
    )


# ---- Unified DSSE Receipt Bridge Tests ----


def test_dsse_bridge_roundtrip_and_cross_compat_with_openadapt_types() -> None:
    assert DSSE_PAYLOAD_TYPE_RECORD_RUN_V1 == "application/vnd.in-toto+json"
    assert IN_TOTO_STATEMENT_TYPE == "https://in-toto.io/Statement/v1"
    assert RECORD_RUN_V1_PREDICATE_TYPE == "https://openadapt.ai/record/run/v1"
    assert (
        dsse_pae(DSSE_PAYLOAD_TYPE_RECORD_RUN_V1, b"abc")
        == b"DSSEv1 28 application/vnd.in-toto+json 3 abc"
    )

    types_receipt = _import_openadapt_types_receipt()
    if types_receipt is not None:
        assert DSSE_PAYLOAD_TYPE_RECORD_RUN_V1 == types_receipt.PAYLOAD_TYPE
        assert IN_TOTO_STATEMENT_TYPE == types_receipt.STATEMENT_TYPE
        assert RECORD_RUN_V1_PREDICATE_TYPE == types_receipt.PREDICATE_TYPE
        assert dsse_pae(DSSE_PAYLOAD_TYPE_RECORD_RUN_V1, b"abc") == types_receipt.pae(
            types_receipt.PAYLOAD_TYPE, b"abc"
        )

    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    kernel_rec = _build_verified_kernel_receipt(priv_pem)
    # Backward compatibility: legacy openadapt.kernel.receipt/v1 still verifies.
    assert verify_receipt(kernel_rec, pub_pem) is True

    envelope = kernel_receipt_to_dsse_record(kernel_rec, priv_pem, surface="dom")
    assert envelope["payloadType"] == DSSE_PAYLOAD_TYPE_RECORD_RUN_V1
    assert len(envelope["signatures"]) == 1
    assert envelope["signatures"][0]["keyid"] == dsse_key_id(pub_pem)

    ok, statement, reason = verify_unified_dsse_receipt(envelope, pub_pem)
    assert ok is True
    assert reason == "ok"
    assert statement["_type"] == IN_TOTO_STATEMENT_TYPE
    assert statement["predicateType"] == RECORD_RUN_V1_PREDICATE_TYPE
    assert statement["predicate"]["outcome"] == "VERIFIED"
    assert statement["predicate"]["checks"]["lines_confirmed"] == 1
    assert statement["predicate"]["checks"]["lines_refuted"] == 0
    assert statement["predicate"]["evidence_scope"]["word"] == "VERIFIED"
    assert statement["predicate"]["evidence_scope"]["agent_used"] == "openadapt-kernel:dom"

    # Zero-PHI: no plaintext URLs or field values inside the signed DSSE payload.
    raw_payload = base64.b64decode(envelope["payload"]).decode("utf-8")
    assert "CLM-8821" not in raw_payload
    assert "425.00" not in raw_payload
    assert "CONF-9910" not in raw_payload
    assert "https://claims.example.test" not in raw_payload

    # Cross-compatibility: official openadapt_types.receipt.verify_receipt accepts the envelope.
    if types_receipt is not None:
        pub_obj = serialization.load_pem_public_key(pub_pem)
        pub_raw = pub_obj.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        kid = types_receipt.key_id(pub_raw)
        assert kid == envelope["signatures"][0]["keyid"]
        registry = [
            types_receipt.RoleKey(
                key_id=kid,
                public_key=base64.b64encode(pub_raw).decode("ascii"),
                role="this_computer",
            )
        ]
        checked = types_receipt.verify_receipt(envelope, registry)
        assert checked.ok is True, (
            f"openadapt_types refused bridged receipt: {checked.reason} ({checked.detail})"
        )
        assert checked.outcome == "VERIFIED"


def test_dsse_bridge_supports_key_objects_raw_bytes_and_redacts_debug_receipts() -> None:
    priv_obj = Ed25519PrivateKey.generate()
    pub_obj = priv_obj.public_key()
    priv_pem = priv_obj.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_raw = pub_obj.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )

    debug_kernel_rec = _build_verified_kernel_receipt(
        priv_pem, include_plaintext_values=True, channel="api_read"
    )
    envelope = kernel_receipt_to_dsse_record(debug_kernel_rec, priv_obj, surface="canvas")

    ok_obj, stmt_obj, reason_obj = verify_unified_dsse_receipt(envelope, pub_obj)
    assert ok_obj is True and reason_obj == "ok"
    assert stmt_obj["predicate"]["evidence_scope"]["check_level"] == "system_of_record"
    assert stmt_obj["predicate"]["evidence_scope"]["basis"] == "system_api"

    ok_raw, _, reason_raw = verify_unified_dsse_receipt(envelope, pub_raw)
    assert ok_raw is True and reason_raw == "ok"

    # Even when source receipt had include_plaintext_values=True, DSSE statement stays zero-PHI.
    raw_payload = base64.b64decode(envelope["payload"]).decode("utf-8")
    assert "CLM-8821" not in raw_payload
    assert "claims.example.test" not in raw_payload


def test_dsse_bridge_rejects_one_byte_payload_tamper_and_wrong_key() -> None:
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    _, other_pub_pem = generate_ephemeral_ed25519_keypair()
    kernel_rec = _build_verified_kernel_receipt(priv_pem)
    envelope = kernel_receipt_to_dsse_record(kernel_rec, priv_pem, surface="dom")

    # 1-byte payload tamper
    raw_payload = bytearray(base64.b64decode(envelope["payload"]))
    raw_payload[-2] ^= 0x01
    tampered_payload_env = {
        **envelope,
        "payload": base64.b64encode(bytes(raw_payload)).decode("ascii"),
    }
    ok, stmt, reason = verify_unified_dsse_receipt(tampered_payload_env, pub_pem)
    assert ok is False
    assert stmt == {}
    assert reason == "bad_signature"

    # 1-byte signature tamper
    raw_sig = bytearray(base64.b64decode(envelope["signatures"][0]["sig"]))
    raw_sig[0] ^= 0x01
    tampered_sig_env = {
        **envelope,
        "signatures": [
            {
                "keyid": envelope["signatures"][0]["keyid"],
                "sig": base64.b64encode(bytes(raw_sig)).decode("ascii"),
            }
        ],
    }
    ok_sig, _, reason_sig = verify_unified_dsse_receipt(tampered_sig_env, pub_pem)
    assert ok_sig is False
    assert reason_sig == "bad_signature"

    # Wrong public key
    ok_key, _, reason_key = verify_unified_dsse_receipt(envelope, other_pub_pem)
    assert ok_key is False
    assert reason_key == "bad_signature"

    # Wrong payloadType
    wrong_type_env = {**envelope, "payloadType": "application/json"}
    ok_type, _, reason_type = verify_unified_dsse_receipt(wrong_type_env, pub_pem)
    assert ok_type is False
    assert reason_type == "unknown_payload_type"


def test_dsse_bridge_never_upgrades_unverified_or_halted_receipts() -> None:
    types_receipt = _import_openadapt_types_receipt()
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()

    ledger = ObligationLedger(episode_id="ep-halted-002")
    ledger.add_obligation(
        "primary_commit", "Submit order", target_system="https://erp.example.test"
    )
    ledger.finalize("error", error_detail="readback_mismatch")
    halted_rec = mint_receipt(ledger, "erp-order-v1", priv_pem, allow_escalation_receipt=True)

    env = kernel_receipt_to_dsse_record(halted_rec, priv_pem, surface="citrix")
    ok, stmt, reason = verify_unified_dsse_receipt(env, pub_pem)
    assert ok is True and reason == "ok"
    assert stmt["predicate"]["outcome"] == "STOPPED"
    assert stmt["predicate"]["evidence_scope"]["word"] == "RECORDED"
    assert stmt["predicate"]["evidence_scope"]["agent_used"] == "openadapt-kernel:citrix"

    # Also verify cross-compat for STOPPED receipts with openadapt_types.
    if types_receipt is not None:
        pub_obj = serialization.load_pem_public_key(pub_pem)
        pub_raw = pub_obj.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        registry = [
            types_receipt.RoleKey(
                key_id=types_receipt.key_id(pub_raw),
                public_key=base64.b64encode(pub_raw).decode("ascii"),
                role="this_computer",
            )
        ]
        checked = types_receipt.verify_receipt(env, registry)
        assert checked.ok is True
        assert checked.outcome == "STOPPED"

    # Synthetic tampered-in-transit kernel receipt claiming VERIFIED without proof must downgrade.
    forged_payload = {
        "schema": "openadapt.kernel.receipt/v1",
        "episode_id": "ep-forged-003",
        "workflow_name": "erp-order-v1",
        "outcome": "VERIFIED",
        "redacted": True,
        "escalation_reason": "",
        "issued_at_utc": "2026-11-29T15:30:00Z",
        "obligations": {
            "primary_commit": {
                "state": "PENDING",
                "target_system": "erp.example.test",
                "proof": None,
            }
        },
    }
    forged_canonical = json.dumps(forged_payload, sort_keys=True, separators=(",", ":")).encode()
    import hashlib

    downgraded_env = kernel_receipt_to_dsse_record(
        {
            "payload": forged_payload,
            "sha256": hashlib.sha256(forged_canonical).hexdigest(),
            "signature_b64": "",
        },
        priv_pem,
        surface="rdp",
    )
    ok_d, stmt_d, _ = verify_unified_dsse_receipt(downgraded_env, pub_pem)
    assert ok_d is True
    assert stmt_d["predicate"]["outcome"] == "UNKNOWN"
    assert stmt_d["predicate"]["reason_code"] == "unverified_write"


# ---- Mock Non-DOM Pixel Backends & Grounders ----


@dataclass(frozen=True)
class _FlowLikePoint:
    x: int
    y: int


@dataclass(frozen=True)
class _FlowLikeRegion:
    x: int
    y: int
    w: int
    h: int


@dataclass(frozen=True)
class _FlowLikeGrounderMatch:
    point: _FlowLikePoint
    region: _FlowLikeRegion
    confidence: float


class MockCanvasBrowserBackend:
    """Stateful mock matching openadapt_flow.backends.CanvasBrowserBackend."""

    def __init__(self, *, commit_persists: bool = True, tamper_value: Optional[str] = None) -> None:
        self.fields: Dict[str, str] = {"account_id": "", "amount": ""}
        self.committed: Dict[str, str] = {}
        self.focused_field: Optional[str] = None
        self.actions: List[Tuple[str, Any]] = []
        self.commit_persists = commit_persists
        self.tamper_value = tamper_value
        self.submit_clicks = 0

    def screenshot(self) -> bytes:
        snapshot = {
            "staged": dict(self.fields),
            "committed": dict(self.committed),
        }
        return json.dumps(snapshot, sort_keys=True).encode("utf-8")

    def click(self, x: int, y: int, *, double: bool = False) -> None:
        self.actions.append(("click", (x, y, double)))
        if (x, y) == (120, 80):
            self.focused_field = "account_id"
        elif (x, y) == (120, 140):
            self.focused_field = "amount"
        elif (x, y) == (300, 220):
            self.submit_clicks += 1
            if self.commit_persists:
                self.committed = dict(self.fields)
                if self.tamper_value is not None:
                    self.committed["amount"] = self.tamper_value

    def type_text(self, text: str) -> None:
        self.actions.append(("type_text", text))
        if self.focused_field is not None:
            self.fields[self.focused_field] = text

    def press(self, key: str) -> None:
        self.actions.append(("press", key))
        if key == "Backspace" and self.focused_field is not None:
            self.fields[self.focused_field] = ""

    def refresh(self) -> None:
        """Reload the view: the editor closes, only what persisted shows."""
        self.actions.append(("refresh", None))
        self.fields = {k: "" for k in self.fields}
        self.focused_field = None


class MockCitrixWorkspaceBackend(MockCanvasBrowserBackend):
    """Stateful mock matching CitrixWorkspaceBackend (using press_key alias)."""

    def press_key(self, key: str) -> None:
        self.actions.append(("press_key", key))
        if key == "Backspace" and self.focused_field is not None:
            self.fields[self.focused_field] = ""


class _MockConstellationGrounder:
    """Mock grounder returning openadapt_flow GrounderMatch-shaped results or abstaining."""

    def __init__(
        self,
        targets: Dict[str, Optional[Tuple[int, int, float]]],
        *,
        use_grounded_point: bool = False,
    ) -> None:
        self.targets = targets
        self.use_grounded_point = use_grounded_point
        self.calls: List[Tuple[str, Optional[str]]] = []

    def locate(
        self,
        screen_png: bytes,
        intent: str,
        ocr_text: Optional[str] = None,
    ) -> Any:
        self.calls.append((intent, ocr_text))
        key = ocr_text or intent
        entry = self.targets.get(key)
        if entry is None:
            return None
        x, y, conf = entry
        if self.use_grounded_point:
            return GroundedPoint(x=x, y=y, confidence=conf)
        return _FlowLikeGrounderMatch(
            point=_FlowLikePoint(x=x, y=y),
            region=_FlowLikeRegion(x=x - 20, y=y - 10, w=40, h=20),
            confidence=conf,
        )


def _mock_ocr_oracle(png_bytes: bytes) -> str:
    data = json.loads(png_bytes.decode("utf-8"))
    source = data["committed"] if data["committed"] else data["staged"]
    return "\n".join(f"{k}: {v}" for k, v in source.items() if v)


def _make_pack(*, stage: str = "VERIFIED_AUTOPILOT") -> PortalPack:
    return PortalPack(
        pack_id="canvas-invoice-v1",
        portal_origin="https://vdi-portal.example.test/invoices",
        variable_fields=["account_id", "amount"],
        static_defaults={},
        provenance_map={"account_id": "account_id", "amount": "amount"},
        readback_url_pattern="https://vdi-portal.example.test/invoices/confirm",
        stage=stage,  # type: ignore[arg-type]
        shadow_passes=5,
    )


# ---- Non-DOM Backend Adapter Tests ----


def test_nondom_executor_canvas_verified_autopilot_emits_verified_dsse_receipt() -> None:
    types_receipt = _import_openadapt_types_receipt()
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()

    backend = MockCanvasBrowserBackend(commit_persists=True)
    assert isinstance(backend, PixelSurfaceBackend)

    grounder = _MockConstellationGrounder(
        {
            "account_id": (120, 80, 0.94),
            "amount": (120, 140, 0.91),
            "Submit Invoice": (300, 220, 0.96),
        }
    )
    executor = NonDomKernelExecutor(
        backend=backend,
        grounder=grounder,
        ocr_oracle=_mock_ocr_oracle,
        surface="canvas",
        private_key=priv_pem,
    )

    pack = _make_pack(stage="VERIFIED_AUTOPILOT")
    dossier = {"account_id": "ACC-77201", "amount": "1250.00"}
    res = executor.execute(
        pack,
        dossier,
        allow_commit=True,
        commit_intent="Click Submit Invoice",
        commit_ocr_text="Submit Invoice",
        post_commit_refresh=backend.refresh,
    )

    assert res.outcome == "VERIFIED"
    assert res.surface == "canvas"
    assert res.commit_executed is True
    assert res.readback_verified is True
    assert res.mismatched_fields == []
    assert backend.submit_clicks == 1
    assert res.kernel_receipt is not None
    assert verify_receipt(res.kernel_receipt, pub_pem) is True

    assert res.dsse_receipt is not None
    ok, stmt, reason = verify_unified_dsse_receipt(res.dsse_receipt, pub_pem)
    assert ok is True and reason == "ok"
    assert stmt["predicate"]["outcome"] == "VERIFIED"
    assert stmt["predicate"]["model_calls"] == 3
    assert stmt["predicate"]["evidence_scope"]["agent_used"] == "openadapt-kernel:canvas"
    assert (
        stmt["predicate"]["evidence_scope"]["verifier_adapter"]
        == "openadapt-kernel-ocr-readback:canvas"
    )

    # Verify cross-compatibility with openadapt_types.receipt.verify_receipt.
    if types_receipt is not None:
        pub_obj = serialization.load_pem_public_key(pub_pem)
        pub_raw = pub_obj.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        registry = [
            types_receipt.RoleKey(
                key_id=types_receipt.key_id(pub_raw),
                public_key=base64.b64encode(pub_raw).decode("ascii"),
                role="this_computer",
            )
        ]
        checked = types_receipt.verify_receipt(res.dsse_receipt, registry)
        assert checked.ok is True
        assert checked.outcome == "VERIFIED"


def test_nondom_executor_citrix_autodetect_and_draft_to_commit_safe_by_default() -> None:
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()

    backend = MockCitrixWorkspaceBackend(commit_persists=True)
    grounder = _MockConstellationGrounder(
        {
            "account_id": (120, 80, 0.90),
            "amount": (120, 140, 0.88),
            "Submit": (300, 220, 0.95),
        },
        use_grounded_point=True,
    )
    executor = NonDomKernelExecutor(
        backend=backend,
        grounder=grounder,
        ocr_oracle=_mock_ocr_oracle,
        private_key=priv_pem,
    )
    assert executor.surface == "citrix"

    # Default allow_commit=False keeps execution DRAFT_TO_COMMIT safe even on a promoted pack.
    pack = _make_pack(stage="VERIFIED_AUTOPILOT")
    steps = [
        NonDomStep(
            step_id="s1",
            action="fill",
            intent="Fill account",
            field_name="account_id",
            ocr_text="account_id",
            clear_before_type=True,
        ),
        NonDomStep(
            step_id="s2",
            action="fill",
            intent="Fill amount",
            field_name="amount",
            ocr_text="amount",
        ),
        NonDomStep(
            step_id="s3",
            action="commit",
            intent="Click Submit",
            ocr_text="Submit",
        ),
    ]
    res = executor.execute(
        pack,
        {"account_id": "ACC-3001", "amount": "89.50"},
        steps=steps,
    )

    assert res.outcome == "READY_FOR_HUMAN_COMMIT"
    assert res.surface == "citrix"
    assert res.commit_executed is False
    assert backend.submit_clicks == 0
    assert any(act[0] == "press_key" for act in backend.actions)
    assert res.dsse_receipt is not None
    ok, stmt, _ = verify_unified_dsse_receipt(res.dsse_receipt, pub_pem)
    assert ok is True
    assert stmt["predicate"]["outcome"] == "STOPPED"
    assert stmt["predicate"]["evidence_scope"]["agent_used"] == "openadapt-kernel:citrix"


def test_nondom_executor_halts_when_grounding_abstains_zero_false_verified_receipts() -> None:
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()

    backend = MockCanvasBrowserBackend(commit_persists=True)
    # Second field abstains (returns None).
    grounder = _MockConstellationGrounder(
        {
            "account_id": (120, 80, 0.92),
            "amount": None,
            "Submit": (300, 220, 0.95),
        }
    )
    executor = NonDomKernelExecutor(
        backend=backend,
        grounder=grounder,
        ocr_oracle=_mock_ocr_oracle,
        surface="canvas",
        private_key=priv_pem,
    )

    res = executor.execute(
        _make_pack(stage="VERIFIED_AUTOPILOT"),
        {"account_id": "ACC-5510", "amount": "410.00"},
        allow_commit=True,
        commit_intent="Submit",
        commit_ocr_text="Submit",
    )

    assert res.outcome == "HALTED"
    assert res.reason.startswith("grounding_abstained:")
    assert res.commit_executed is False
    assert res.readback_verified is False
    assert backend.submit_clicks == 0
    assert res.dsse_receipt is not None
    ok, stmt, _ = verify_unified_dsse_receipt(res.dsse_receipt, pub_pem)
    assert ok is True
    assert stmt["predicate"]["outcome"] == "STOPPED"

    # Low-confidence commit button grounding also abstains before clicking submit.
    backend_low = MockCanvasBrowserBackend(commit_persists=True)
    low_conf_grounder = _MockConstellationGrounder(
        {
            "account_id": (120, 80, 0.92),
            "amount": (120, 140, 0.91),
            "Submit": (300, 220, 0.20),  # below default min_confidence=0.45
        }
    )
    exec_low = NonDomKernelExecutor(
        backend=backend_low,
        grounder=low_conf_grounder,
        ocr_oracle=_mock_ocr_oracle,
        surface="citrix",
        private_key=priv_pem,
    )
    res_low = exec_low.execute(
        _make_pack(stage="VERIFIED_AUTOPILOT"),
        {"account_id": "ACC-5510", "amount": "410.00"},
        allow_commit=True,
        commit_intent="Submit",
        commit_ocr_text="Submit",
    )
    assert res_low.outcome == "HALTED"
    assert res_low.reason.startswith("commit_grounding_abstained:")
    assert backend_low.submit_clicks == 0
    assert res_low.dsse_receipt is not None
    ok_low, stmt_low, _ = verify_unified_dsse_receipt(res_low.dsse_receipt, pub_pem)
    assert ok_low is True
    assert stmt_low["predicate"]["outcome"] == "STOPPED"


def test_nondom_executor_refuses_verified_receipt_when_ocr_readback_disagrees() -> None:
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()

    # Backend silently corrupts persisted amount after commit.
    backend = MockCanvasBrowserBackend(commit_persists=True, tamper_value="9999.99")
    grounder = _MockConstellationGrounder(
        {
            "account_id": (120, 80, 0.93),
            "amount": (120, 140, 0.90),
            "Submit": (300, 220, 0.95),
        }
    )
    executor = NonDomKernelExecutor(
        backend=backend,
        grounder=grounder,
        ocr_oracle=_mock_ocr_oracle,
        surface="canvas",
        private_key=priv_pem,
    )

    res = executor.execute(
        _make_pack(stage="VERIFIED_AUTOPILOT"),
        {"account_id": "ACC-9001", "amount": "125.00"},
        allow_commit=True,
        commit_intent="Submit",
        commit_ocr_text="Submit",
        post_commit_refresh=backend.refresh,
    )

    assert res.outcome == "ESCALATED"
    assert res.reason == "post_commit_readback_mismatch"
    assert res.commit_executed is True
    assert res.readback_verified is False
    assert res.mismatched_fields == ["amount"]
    assert res.dsse_receipt is not None
    ok, stmt, _ = verify_unified_dsse_receipt(res.dsse_receipt, pub_pem)
    assert ok is True
    assert stmt["predicate"]["outcome"] == "STOPPED"
    assert stmt["predicate"]["evidence_scope"]["word"] == "RECORDED"


def test_nondom_executor_enforces_prepare_card_anti_rubber_stamping() -> None:
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()

    backend = MockCanvasBrowserBackend(commit_persists=True)
    grounder = _MockConstellationGrounder(
        {
            "account_id": (120, 80, 0.93),
            "amount": (120, 140, 0.90),
            "Submit": (300, 220, 0.95),
        }
    )
    executor = NonDomKernelExecutor(
        backend=backend,
        grounder=grounder,
        ocr_oracle=_mock_ocr_oracle,
        surface="citrix",
        private_key=priv_pem,
    )

    card = PrepareCard(
        card_id="prep-citrix-01",
        portal_origin="https://vdi-portal.example.test/invoices",
        staged_bindings={0: "$account_id"},
        unresolved_slots=[
            UnresolvedSlot(
                control_idx=1,
                control_label="amount",
                reason="ambiguous_numeric_slot",
                candidate_vars=("amount",),
            )
        ],
        control_labels={0: "account_id", 1: "amount"},
    )
    pack = _make_pack(stage="VERIFIED_AUTOPILOT")
    dossier = {"account_id": "ACC-1111", "amount": "55.00"}

    # Missing resolution halts with zero backend actions.
    res_missing = executor.execute(pack, dossier, prepare_card=card, allow_commit=True)
    assert res_missing.outcome == "PREPARE_REQUIRED"
    assert res_missing.reason == "unresolved_prepare_slots"
    assert backend.actions == []
    assert res_missing.dsse_receipt is not None
    ok_m, stmt_m, _ = verify_unified_dsse_receipt(res_missing.dsse_receipt, pub_pem)
    assert ok_m is True and stmt_m["predicate"]["outcome"] == "STOPPED"

    # Rubber-stamp approve_all=True is rejected with zero backend actions.
    bad_res = PrepareResolution(
        card_id="prep-citrix-01",
        operator_id="op-1",
        slot_bindings={},
        approve_all=True,
    )
    res_rubber = executor.execute(
        pack,
        dossier,
        prepare_card=card,
        prepare_resolution=bad_res,
        allow_commit=True,
    )
    assert res_rubber.outcome == "PREPARE_REQUIRED"
    assert res_rubber.reason == "rubber_stamp_rejected"
    assert backend.actions == []

    # Explicit slot binding succeeds end-to-end.
    good_res = PrepareResolution(
        card_id="prep-citrix-01",
        operator_id="op-1",
        slot_bindings={1: "$amount"},
        approve_all=False,
    )
    res_ok = executor.execute(
        pack,
        dossier,
        prepare_card=card,
        prepare_resolution=good_res,
        allow_commit=True,
        commit_intent="Submit",
        commit_ocr_text="Submit",
        post_commit_refresh=backend.refresh,
    )
    assert res_ok.outcome == "VERIFIED"
    assert res_ok.readback_verified is True
    assert res_ok.dsse_receipt is not None
    ok_v, stmt_v, _ = verify_unified_dsse_receipt(res_ok.dsse_receipt, pub_pem)
    assert ok_v is True and stmt_v["predicate"]["outcome"] == "VERIFIED"


def test_nondom_executor_halts_on_staged_readback_mismatch_before_commit() -> None:
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()

    backend = MockCanvasBrowserBackend(commit_persists=True)
    grounder = _MockConstellationGrounder(
        {
            "account_id": (120, 80, 0.93),
            "amount": (120, 140, 0.90),
            "Submit": (300, 220, 0.95),
        }
    )

    class _StructuredOcrOracle:
        def read_text(self, png_bytes: bytes) -> Dict[str, str]:
            data = json.loads(png_bytes.decode("utf-8"))
            # Simulate dropped keystrokes in the staged amount field.
            return {"account_id": data["staged"]["account_id"], "amount": "0.00"}

    executor = NonDomKernelExecutor(
        backend=backend,
        grounder=grounder,
        ocr_oracle=_StructuredOcrOracle(),
        surface="canvas",
        private_key=priv_pem,
    )
    res = executor.execute(
        _make_pack(stage="VERIFIED_AUTOPILOT"),
        {"account_id": "ACC-2200", "amount": "750.00"},
        allow_commit=True,
        commit_intent="Submit",
        commit_ocr_text="Submit",
    )
    assert res.outcome == "HALTED"
    assert res.reason == "staged_readback_mismatch"
    assert res.commit_executed is False
    assert backend.submit_clicks == 0
    assert res.mismatched_fields == ["amount"]
    assert res.dsse_receipt is not None
    ok, stmt, _ = verify_unified_dsse_receipt(res.dsse_receipt, pub_pem)
    assert ok is True and stmt["predicate"]["outcome"] == "STOPPED"


def test_dsse_verifier_rejects_non_canonical_json_even_with_valid_signature() -> None:
    priv_obj = Ed25519PrivateKey.generate()
    pub_obj = priv_obj.public_key()
    priv_pem = priv_obj.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    kernel_rec = _build_verified_kernel_receipt(priv_pem)
    env = kernel_receipt_to_dsse_record(kernel_rec, priv_obj, surface="dom")
    stmt = json.loads(base64.b64decode(env["payload"]).decode("utf-8"))

    # Re-encode with pretty whitespace (non-canonical) and sign with valid key.
    non_canonical_bytes = json.dumps(stmt, indent=2).encode("utf-8")
    sig = priv_obj.sign(dsse_pae(DSSE_PAYLOAD_TYPE_RECORD_RUN_V1, non_canonical_bytes))
    non_canonical_env = {
        "payloadType": DSSE_PAYLOAD_TYPE_RECORD_RUN_V1,
        "payload": base64.b64encode(non_canonical_bytes).decode("ascii"),
        "signatures": [
            {
                "keyid": dsse_key_id(pub_obj),
                "sig": base64.b64encode(sig).decode("ascii"),
            }
        ],
    }
    ok, decoded, reason = verify_unified_dsse_receipt(non_canonical_env, pub_obj)
    assert ok is False
    assert decoded == {}
    assert reason == "non_canonical_json_payload"


def test_nondom_autonomy_stage_override_cannot_raise_the_pack_stage() -> None:
    """A DRAFT_TO_COMMIT or SHADOW pack stays draft even when the caller asks for autopilot."""
    for pack_stage in ("DRAFT_TO_COMMIT", "SHADOW", "NOT_A_STAGE"):
        backend = MockCanvasBrowserBackend(commit_persists=True)
        grounder = _MockConstellationGrounder(
            {
                "account_id": (120, 80, 0.94),
                "amount": (120, 140, 0.91),
                "Submit Invoice": (300, 220, 0.96),
            }
        )
        executor = NonDomKernelExecutor(
            backend=backend,
            grounder=grounder,
            ocr_oracle=_mock_ocr_oracle,
            surface="canvas",
        )
        res = executor.execute(
            _make_pack(stage=pack_stage),
            {"account_id": "ACC-77201", "amount": "1250.00"},
            autonomy_stage="VERIFIED_AUTOPILOT",
            allow_commit=True,
            commit_intent="Click Submit Invoice",
            commit_ocr_text="Submit Invoice",
        )
        assert res.outcome == "READY_FOR_HUMAN_COMMIT", pack_stage
        assert res.commit_executed is False
        assert backend.submit_clicks == 0
        assert res.autonomy_stage == ("SHADOW" if pack_stage == "NOT_A_STAGE" else pack_stage)


def test_nondom_autonomy_stage_override_can_lower_the_pack_stage() -> None:
    backend = MockCanvasBrowserBackend(commit_persists=True)
    grounder = _MockConstellationGrounder(
        {
            "account_id": (120, 80, 0.94),
            "amount": (120, 140, 0.91),
            "Submit Invoice": (300, 220, 0.96),
        }
    )
    executor = NonDomKernelExecutor(
        backend=backend, grounder=grounder, ocr_oracle=_mock_ocr_oracle, surface="canvas"
    )
    res = executor.execute(
        _make_pack(stage="VERIFIED_AUTOPILOT"),
        {"account_id": "ACC-77201", "amount": "1250.00"},
        autonomy_stage="DRAFT_TO_COMMIT",
        allow_commit=True,
        commit_intent="Click Submit Invoice",
        commit_ocr_text="Submit Invoice",
    )
    assert res.outcome == "READY_FOR_HUMAN_COMMIT"
    assert res.autonomy_stage == "DRAFT_TO_COMMIT"
    assert backend.submit_clicks == 0


def _commit_executor(backend: Any, priv_pem: bytes) -> NonDomKernelExecutor:
    grounder = _MockConstellationGrounder(
        {
            "account_id": (120, 80, 0.94),
            "amount": (120, 140, 0.91),
            "Submit Invoice": (300, 220, 0.96),
        }
    )
    return NonDomKernelExecutor(
        backend=backend,
        grounder=grounder,
        ocr_oracle=_mock_ocr_oracle,
        surface="canvas",
        private_key=priv_pem,
    )


def _commit(executor: NonDomKernelExecutor, **kwargs: Any) -> Any:
    return executor.execute(
        _make_pack(stage="VERIFIED_AUTOPILOT"),
        {"account_id": "ACC-77201", "amount": "1250.00"},
        allow_commit=True,
        commit_intent="Click Submit Invoice",
        commit_ocr_text="Submit Invoice",
        **kwargs,
    )


def test_a_save_that_did_not_persist_is_never_verified_without_a_reload() -> None:
    # Regression: with no reload, OCR read the editor the commit left on
    # screen and signed VERIFIED with basis fresh_reload for a save that
    # never persisted.
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    backend = MockCanvasBrowserBackend(commit_persists=False)
    res = _commit(_commit_executor(backend, priv_pem))
    assert backend.committed == {}
    assert res.outcome != "VERIFIED"
    assert res.readback_verified is False
    assert res.dsse_receipt is not None
    ok, stmt, _ = verify_unified_dsse_receipt(res.dsse_receipt, pub_pem)
    assert ok is True
    assert stmt["predicate"]["outcome"] != "VERIFIED"
    assert stmt["predicate"]["evidence_scope"]["word"] == "RECORDED"


def test_a_reload_channel_needs_a_reload_even_when_the_save_persisted() -> None:
    priv_pem, _ = generate_ephemeral_ed25519_keypair()
    for channel in ("fresh_reload", "cross_tab"):
        backend = MockCanvasBrowserBackend(commit_persists=True)
        res = _commit(_commit_executor(backend, priv_pem), readback_channel=channel)
        assert res.outcome == "ESCALATED"
        assert res.reason == "readback_without_reload"
        assert res.commit_executed is True


def test_a_reload_shows_a_save_that_did_not_persist() -> None:
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    backend = MockCanvasBrowserBackend(commit_persists=False)
    res = _commit(_commit_executor(backend, priv_pem), post_commit_refresh=backend.refresh)
    assert res.outcome == "ESCALATED"
    assert res.reason == "post_commit_readback_mismatch"
    persisted = MockCanvasBrowserBackend(commit_persists=True)
    good = _commit(_commit_executor(persisted, priv_pem), post_commit_refresh=persisted.refresh)
    assert good.outcome == "VERIFIED"
    ok, stmt, _ = verify_unified_dsse_receipt(good.dsse_receipt, pub_pem)
    assert ok and stmt["predicate"]["evidence_scope"]["basis"] == "fresh_reload"


def test_an_async_reload_that_never_ran_is_not_a_reload() -> None:
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    backend = MockCanvasBrowserBackend(commit_persists=False)

    async def refresh() -> None:  # never awaited by the executor
        backend.refresh()

    res = _commit(_commit_executor(backend, priv_pem), post_commit_refresh=refresh)
    assert res.outcome == "ESCALATED"
    assert res.reason == "readback_without_reload"
    assert ("refresh", None) not in backend.actions
    assert res.dsse_receipt is not None
    ok, stmt, _ = verify_unified_dsse_receipt(res.dsse_receipt, pub_pem)
    assert ok is True
    assert stmt["predicate"]["outcome"] != "VERIFIED"


def test_an_async_generator_reload_that_never_ran_is_not_a_reload() -> None:
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    backend = MockCanvasBrowserBackend(commit_persists=False)

    async def refresh():  # async generator: not awaitable, body never runs
        backend.refresh()
        yield None

    res = _commit(_commit_executor(backend, priv_pem), post_commit_refresh=refresh)
    assert res.outcome == "ESCALATED"
    assert res.reason == "readback_without_reload"
    assert ("refresh", None) not in backend.actions
    assert res.dsse_receipt is not None
    ok, stmt, _ = verify_unified_dsse_receipt(res.dsse_receipt, pub_pem)
    assert ok is True
    assert stmt["predicate"]["outcome"] != "VERIFIED"
    assert stmt["predicate"]["evidence_scope"]["word"] == "RECORDED"


def test_an_unknown_proof_channel_is_never_promoted_to_a_reload() -> None:
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    receipt = _build_verified_kernel_receipt(priv_pem)
    receipt.pop("sha256", None)
    ob = next(iter(receipt["payload"]["obligations"].values()))
    ob["proof"]["channel"] = "screen_glance"
    envelope = kernel_receipt_to_dsse_record(receipt, priv_pem, surface="dom")
    ok, stmt, reason = verify_unified_dsse_receipt(envelope, pub_pem)
    assert ok, reason
    assert stmt["predicate"]["outcome"] != "VERIFIED"
    assert stmt["predicate"]["lines"][0]["check"] == "not_checked"


def test_a_generator_reload_raising_on_close_still_signs_escalation_receipt() -> None:
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    backend = MockCanvasBrowserBackend(commit_persists=False)

    def refresh():
        def _gen():
            try:
                yield None
            finally:
                raise RuntimeError("cleanup boom")

        gen = _gen()
        next(gen)
        return gen

    res = _commit(_commit_executor(backend, priv_pem), post_commit_refresh=refresh)
    assert res.outcome == "ESCALATED"
    assert res.reason == "readback_without_reload"
    assert res.dsse_receipt is not None
    ok, stmt, _ = verify_unified_dsse_receipt(res.dsse_receipt, pub_pem)
    assert ok is True
    assert stmt["predicate"]["outcome"] != "VERIFIED"
    assert stmt["predicate"]["evidence_scope"]["word"] == "RECORDED"
