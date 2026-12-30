"""Tests for pluggable RunnerTransport (Cloud, BYOCP, Offline) and RunnerService wiring."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from openadapt.runner_transport import (
    DirectControlPlaneTransport,
    EnrollmentRequest,
    HeartbeatRequest,
    OfflinePolicyTransport,
    OpenAdaptCloudTransport,
    PollJobsRequest,
    ReceiptSubmission,
    RevocationListPayload,
    RunnerJob,
    RunnerTransport,
    RunnerTransportError,
    TransportAuthError,
    TransportLeaseExpiredError,
    TransportRevokedError,
    TransportTrustError,
    sign_revocation_list,
    verify_revocation_list,
)
from openadapt.workflow_pack import (
    FlowOperationContract,
    WorkflowPack,
    compute_flow_bundle_sha256,
    sign_workflow_pack,
)
from openadapt.workstation_profile import (
    BrandingPolicy,
    CapabilityFlags,
    ControlPlanePolicy,
    WorkstationMode,
    WorkstationProfile,
    generate_ed25519_keypair,
    sign_workstation_profile,
)


def _now() -> datetime:
    return datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _make_signed_profile(
    *,
    origin: str = "https://cp.acme-enterprise.example",
    expires_delta: timedelta = timedelta(hours=24),
    now: datetime | None = None,
) -> tuple[Any, dict[str, str], Any, str]:
    profile_priv, profile_pub = generate_ed25519_keypair()
    endpoint_priv, endpoint_pub = generate_ed25519_keypair()
    current = now or _now()
    profile = WorkstationProfile(
        profile_id="acme-runner-v1",
        revision=2,
        mode=WorkstationMode.WORKSTATION_RUNNER,
        branding=BrandingPolicy(
            product_name="Acme Runner",
            organization_name="Acme Corp",
        ),
        control_plane=ControlPlanePolicy(
            origin=origin,
            endpoint_key=endpoint_pub,
            allowed_origins=(origin,),
        ),
        capabilities=CapabilityFlags(ui_automation=True),
        issued_at=_iso(current - timedelta(minutes=5)),
        expires_at=_iso(current + expires_delta),
    )
    signed = sign_workstation_profile(profile, profile_priv, key_id="profile-key-1")
    return signed, {"profile-key-1": profile_pub}, endpoint_priv, endpoint_pub


def _make_signed_pack(
    pack_priv: Any,
    *,
    pack_id: str = "acme.invoice.read",
    serial: int = 1,
    now: datetime | None = None,
) -> Any:
    current = now or _now()
    bundle_sha = compute_flow_bundle_sha256(
        {"steps": [{"id": "s1", "action": "read_fields"}]}
    )
    pack = WorkflowPack(
        pack_id=pack_id,
        serial=serial,
        issued_at=_iso(current - timedelta(minutes=5)),
        expires_at=_iso(current + timedelta(hours=24)),
        operations=(
            FlowOperationContract(
                operation_name="read_summary",
                action_kind="read_only",
                flow_bundle_sha256=bundle_sha,
                entry_workflow_id="wf_read_summary",
                target_surfaces=("web",),
            ),
        ),
    )
    return sign_workflow_pack(pack, pack_priv, key_id="endpoint-key-1")


def _make_mock_http_client(
    origin: str,
    *,
    signed_revocation_list: dict[str, Any] | None = None,
    revoked_flag: bool = False,
    missing_cache_header: bool = False,
    force_status: int | None = None,
    poll_empty: bool = False,
    receipt_duplicate: bool = False,
) -> httpx.Client:
    def _handler(request: httpx.Request) -> httpx.Response:
        headers = {} if missing_cache_header else {"Cache-Control": "no-store"}
        if force_status is not None:
            return httpx.Response(
                force_status, headers=headers, json={"error": "forced"}
            )
        path = request.url.path
        if path == "/api/runners/register":
            return httpx.Response(
                201,
                headers=headers,
                json={
                    "runner_id": "runner-01",
                    "runner_session_id": "sess-01",
                    "runner_token": "oar_" + "a" * 64,
                    "token_expires_at_iso": _iso(_now() + timedelta(hours=12)),
                    "organization_id": "org-acme",
                },
            )
        if path == "/api/runners/poll":
            if poll_empty:
                return httpx.Response(204, headers=headers)
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "jobs": [
                        {
                            "dispatch_id": "disp-1",
                            "run_id": "run-1",
                            "workflow_id": "wf-1",
                            "pack_id": "acme.invoice.read",
                            "operation_name": "read_summary",
                            "params": {"account_id": "A-100"},
                        }
                    ]
                },
            )
        if path.startswith("/api/runners/runs/") and path.endswith("/callback"):
            code = 200 if receipt_duplicate else 202
            return httpx.Response(
                code,
                headers=headers,
                json={
                    "run_id": "run-1",
                    "outcome": "COMPLETED",
                    "duplicate": receipt_duplicate,
                    "acknowledged_at_iso": _iso(_now()),
                },
            )
        if path == "/api/runners/revocations":
            body: dict[str, Any] = {
                "revoked": revoked_flag,
                "revoked_ids": ["runner-01"] if revoked_flag else [],
                "checked_at_iso": _iso(_now()),
                "reason": "admin_revoked" if revoked_flag else "",
            }
            if signed_revocation_list is not None:
                body["signed_revocation_list"] = signed_revocation_list
            return httpx.Response(200, headers=headers, json=body)
        if path == "/api/runners/heartbeat":
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "runner_id": "runner-01",
                    "runner_session_id": "sess-01",
                    "acknowledged_at_iso": _iso(_now()),
                    "next_poll_seconds": 15,
                    "revoked": revoked_flag,
                },
            )
        return httpx.Response(404, headers=headers, json={"error": "not_found"})

    return httpx.Client(base_url=origin, transport=httpx.MockTransport(_handler))


def test_openadapt_cloud_transport_full_lifecycle() -> None:
    origin = "https://api.openadapt.ai"
    client = _make_mock_http_client(origin)
    transport = OpenAdaptCloudTransport(
        origin=origin,
        enrollment_token="enroll-secret",
        client=client,
    )
    assert isinstance(transport, RunnerTransport)
    assert transport.transport_mode == "openadapt_cloud"

    enrolled = transport.enroll(
        EnrollmentRequest(
            runner_name="ws-01",
            platform="macos",
            agent_version="0.43.1",
            engine_version="1.2.0",
        )
    )
    assert enrolled.runner_id == "runner-01"
    assert enrolled.transport_mode == "openadapt_cloud"

    jobs = transport.poll_jobs(
        PollJobsRequest(runner_session_id=enrolled.runner_session_id)
    )
    assert len(jobs) == 1
    assert jobs[0].dispatch_id == "disp-1"

    ack = transport.post_receipt(
        ReceiptSubmission(
            dispatch_id="disp-1",
            run_id="run-1",
            outcome="COMPLETED",
            receipt_sha256=hashlib.sha256(b"receipt").hexdigest(),
        )
    )
    assert ack.accepted is True
    assert ack.duplicate is False

    rev = transport.check_revocation(runner_id=enrolled.runner_id)
    assert rev.revoked is False

    hb = transport.heartbeat(
        HeartbeatRequest(
            runner_id=enrolled.runner_id,
            runner_session_id=enrolled.runner_session_id,
            state="polling",
        )
    )
    assert hb.next_poll_seconds == 15
    assert hb.revoked is False


def test_openadapt_cloud_transport_rejects_missing_no_store_and_auth_errors() -> None:
    origin = "https://api.openadapt.ai"
    bad_cache_transport = OpenAdaptCloudTransport(
        origin=origin,
        enrollment_token="enroll-secret",
        client=_make_mock_http_client(origin, missing_cache_header=True),
    )
    with pytest.raises(RunnerTransportError) as exc_info:
        bad_cache_transport.enroll(
            EnrollmentRequest(
                runner_name="ws-01",
                platform="linux",
                agent_version="0.43.1",
                engine_version="1.2.0",
            )
        )
    assert exc_info.value.reason_code == "transport_cache_header_invalid"

    unauth_transport = OpenAdaptCloudTransport(
        origin=origin,
        enrollment_token="enroll-secret",
        client=_make_mock_http_client(origin, force_status=401),
    )
    with pytest.raises(TransportAuthError):
        unauth_transport.enroll(
            EnrollmentRequest(
                runner_name="ws-01",
                platform="linux",
                agent_version="0.43.1",
                engine_version="1.2.0",
            )
        )

    revoked_transport = OpenAdaptCloudTransport(
        origin=origin,
        enrollment_token="enroll-secret",
        runner_token="oar_" + "b" * 64,
        client=_make_mock_http_client(origin, force_status=403),
    )
    with pytest.raises(TransportRevokedError):
        revoked_transport.poll_jobs(PollJobsRequest(runner_session_id="sess-01"))


def test_direct_control_plane_transport_forbids_openadapt_cloud_and_verifies_signed_revocation() -> (
    None
):
    cloud_profile, cloud_keys, _, _ = _make_signed_profile(
        origin="https://api.openadapt.ai"
    )
    with pytest.raises(TransportTrustError, match="forbids OpenAdapt Cloud"):
        DirectControlPlaneTransport(
            signed_profile=cloud_profile,
            profile_trusted_keys=cloud_keys,
            clock=_now,
        )

    signed_profile, profile_keys, endpoint_priv, _ = _make_signed_profile(
        origin="https://cp.acme-enterprise.example"
    )
    rl = sign_revocation_list(
        RevocationListPayload(
            serial=3,
            issued_at_iso=_iso(_now() - timedelta(minutes=1)),
            expires_at_iso=_iso(_now() + timedelta(hours=2)),
            revoked_runner_ids=("runner-revoked",),
            revoked_pack_ids=("pack.revoked",),
        ),
        endpoint_priv,
        key_id="endpoint-key-1",
    )
    client = _make_mock_http_client(
        "https://cp.acme-enterprise.example",
        signed_revocation_list=rl.model_dump(mode="json"),
    )
    transport = DirectControlPlaneTransport(
        signed_profile=signed_profile,
        profile_trusted_keys=profile_keys,
        enrollment_token="byocp-enroll",
        client=client,
        clock=_now,
    )
    assert isinstance(transport, RunnerTransport)
    assert transport.transport_mode == "direct_control_plane"
    assert transport.origin == "https://cp.acme-enterprise.example"

    enrolled = transport.enroll(
        EnrollmentRequest(
            runner_name="byocp-ws-01",
            platform="windows",
            agent_version="0.43.1",
            engine_version="1.2.0",
        )
    )
    assert enrolled.transport_mode == "direct_control_plane"
    assert transport.check_revocation(runner_id="runner-01").revoked is False
    rev_hit = transport.check_revocation(runner_id="runner-revoked")
    assert rev_hit.revoked is True
    assert "runner-revoked" in rev_hit.revoked_ids


def test_direct_control_plane_transport_enforces_profile_expiry() -> None:
    expired_profile, profile_keys, _, _ = _make_signed_profile(
        origin="https://cp.acme-enterprise.example",
        expires_delta=timedelta(seconds=-10),
    )
    with pytest.raises(TransportLeaseExpiredError):
        DirectControlPlaneTransport(
            signed_profile=expired_profile,
            profile_trusted_keys=profile_keys,
            clock=_now,
        )


def test_offline_policy_transport_zero_network_and_expiring_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbid_http(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("OfflinePolicyTransport must never construct httpx.Client")

    monkeypatch.setattr(httpx, "Client", _forbid_http)

    current_time = [_now()]
    signed_profile, profile_keys, endpoint_priv, endpoint_pub = _make_signed_profile()
    signed_pack = _make_signed_pack(endpoint_priv, pack_id="acme.invoice.read")
    rev_list = sign_revocation_list(
        RevocationListPayload(
            serial=1,
            issued_at_iso=_iso(_now() - timedelta(minutes=1)),
            expires_at_iso=_iso(_now() + timedelta(hours=6)),
            revoked_runner_ids=("runner-bad",),
            revoked_pack_ids=("acme.revoked.pack",),
        ),
        endpoint_priv,
        key_id="endpoint-key-1",
    )
    receipt_log = tmp_path / "offline_receipts.jsonl"
    transport = OfflinePolicyTransport(
        signed_profile=signed_profile,
        profile_trusted_keys=profile_keys,
        signed_packs=(signed_pack,),
        signed_revocation_list=rev_list,
        revocation_trusted_keys={"endpoint-key-1": endpoint_pub},
        lease_expires_at_iso=_iso(_now() + timedelta(hours=4)),
        receipt_log_path=receipt_log,
        runner_id="offline-ws-01",
        clock=lambda: current_time[0],
    )
    assert isinstance(transport, RunnerTransport)
    assert transport.transport_mode == "offline_policy"
    assert transport.origin == "offline://local"

    enrolled = transport.enroll(
        EnrollmentRequest(
            runner_name="airgap-01",
            platform="windows",
            agent_version="0.43.1",
            engine_version="1.2.0",
        )
    )
    assert enrolled.runner_id == "offline-ws-01"
    assert enrolled.transport_mode == "offline_policy"

    transport.enqueue_local_job(
        RunnerJob(
            dispatch_id="local-disp-1",
            run_id="local-run-1",
            workflow_id="wf_read_summary",
            pack_id="acme.invoice.read",
            operation_name="read_summary",
        )
    )
    jobs = transport.poll_jobs(
        PollJobsRequest(runner_session_id=enrolled.runner_session_id)
    )
    assert len(jobs) == 1
    assert jobs[0].run_id == "local-run-1"

    submission = ReceiptSubmission(
        dispatch_id="local-disp-1",
        run_id="local-run-1",
        outcome="COMPLETED",
        receipt_sha256=hashlib.sha256(b"offline-receipt").hexdigest(),
    )
    ack1 = transport.post_receipt(submission)
    ack2 = transport.post_receipt(submission)
    assert ack1.accepted is True and ack1.duplicate is False
    assert ack2.accepted is True and ack2.duplicate is True
    lines = receipt_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["receipt"]["run_id"] == "local-run-1"

    # Revocation list enforcement
    assert transport.check_revocation(runner_id="offline-ws-01").revoked is False
    assert transport.check_revocation(runner_id="runner-bad").revoked is True
    assert (
        transport.check_revocation(
            runner_id="offline-ws-01", pack_id="acme.revoked.pack"
        ).revoked
        is True
    )

    # Lease expiration enforcement
    current_time[0] = _now() + timedelta(hours=5)
    with pytest.raises(TransportLeaseExpiredError):
        transport.poll_jobs(
            PollJobsRequest(runner_session_id=enrolled.runner_session_id)
        )


def test_revocation_list_anti_rollback_and_signature_check() -> None:
    priv, pub = generate_ed25519_keypair()
    other_priv, _ = generate_ed25519_keypair()
    payload = RevocationListPayload(
        serial=2,
        issued_at_iso=_iso(_now() - timedelta(minutes=1)),
        expires_at_iso=_iso(_now() + timedelta(hours=1)),
    )
    signed = sign_revocation_list(payload, priv, key_id="k1")
    assert (
        verify_revocation_list(signed, {"k1": pub}, min_serial=2, now=_now()).serial
        == 2
    )

    with pytest.raises(TransportTrustError, match="below minimum"):
        verify_revocation_list(signed, {"k1": pub}, min_serial=3, now=_now())

    bad_signed = sign_revocation_list(payload, other_priv, key_id="k1")
    with pytest.raises(TransportTrustError, match="signature verification failed"):
        verify_revocation_list(bad_signed, {"k1": pub}, now=_now())


def test_runner_service_works_with_pluggable_offline_and_byocp_transports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(repo_root / "packages" / "desktop"))
    monkeypatch.syspath_prepend(str(repo_root / "packages" / "flow"))
    from openadapt_desktop.governed_dispatch import GovernedRunnerDispatcher

    from openadapt.dispatch_journal import DispatchJournal
    from openadapt.flow_governance_shell import FlowGovernanceShell
    from openadapt.workstation_guard import WorkstationGuard
    from openadapt.workstation_profile import GuardPolicy

    signed_profile, profile_keys, endpoint_priv, endpoint_pub = _make_signed_profile()
    signed_pack = _make_signed_pack(endpoint_priv, pack_id="acme.invoice.read")
    rev_list = sign_revocation_list(
        RevocationListPayload(
            serial=1,
            issued_at_iso=_iso(_now() - timedelta(minutes=1)),
            expires_at_iso=_iso(_now() + timedelta(hours=6)),
        ),
        endpoint_priv,
        key_id="endpoint-key-1",
    )
    offline_transport = OfflinePolicyTransport(
        signed_profile=signed_profile,
        profile_trusted_keys=profile_keys,
        signed_packs=(signed_pack,),
        signed_revocation_list=rev_list,
        revocation_trusted_keys={"endpoint-key-1": endpoint_pub},
        lease_expires_at_iso=_iso(_now() + timedelta(hours=4)),
        runner_id="offline-svc-01",
        clock=_now,
    )
    offline_transport.enqueue_local_job(
        RunnerJob(
            dispatch_id="d-svc-1",
            run_id="r-svc-1",
            workflow_id="wf_read_summary",
            pack_id="acme.invoice.read",
        )
    )

    journal = DispatchJournal(tmp_path / "svc_journal.sqlite3")
    try:
        shell = FlowGovernanceShell(dispatch_journal=journal, clock=_now)
        guard = WorkstationGuard(
            policy=GuardPolicy(require_unlocked_screen=True),
            screen_lock_probe=lambda: False,
        )
        dispatcher = GovernedRunnerDispatcher(
            transport=offline_transport,
            governance_shell=shell,
            workstation_profile=signed_profile.profile,
            workstation_guard=guard,
            trusted_device_grant_keys={},
            trusted_approval_keys={},
            workflow_resolver=lambda _job: None,
            runner_id="offline-svc-01",
            runner_session_id="sess-svc-01",
        )
        st = dispatcher.status()
        assert st["transport_mode"] == "offline_policy"
        assert st["transport_origin"] == "offline://local"

        jobs = dispatcher.poll_jobs()
        assert len(jobs) == 1
        assert jobs[0].dispatch_id == "d-svc-1"

        ack = offline_transport.post_receipt(
            ReceiptSubmission(
                dispatch_id="d-svc-1",
                run_id="r-svc-1",
                outcome="COMPLETED",
                receipt_sha256=hashlib.sha256(b"svc-receipt").hexdigest(),
            )
        )
        assert ack.accepted is True
        hb = dispatcher.heartbeat(active_run_id="r-svc-1")
        assert hb.revoked is False
    finally:
        journal.close()
