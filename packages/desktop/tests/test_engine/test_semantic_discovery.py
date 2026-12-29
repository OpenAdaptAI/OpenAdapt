"""Canary leak tests and outside-VDI discovery tests for SemanticDiscoveryService."""

from __future__ import annotations

from pathlib import Path

from openadapt_desktop.semantic_discovery import (
    SemanticDiscoveryService,
    abstract_command,
    abstract_window_title,
    probe_vdi_capture,
)


def test_canary_secret_leak_suite_zero_hits_on_disk(tmp_path: Path) -> None:
    svc = SemanticDiscoveryService(tmp_path)
    assert (
        svc.set_policy(
            tier="L2_local_semantic", allowlist_apps=["WindowsApp", "ConnectWise", "PowerShell"]
        )["ok"]
        is True
    )

    canaries = [
        "CANARY-PASS-998877!",
        "CANARY-SHOWPASS-4455!",
        "847291",  # 6-digit MFA OTP
        "123-45-6789",  # SSN
        "alice.secret@clientcorp.com",
        "Jane Doe Chart 9912",
        "sk-canarysecretkey1234567890abcdef",
        "VDI-SECRET-VAULT-TOKEN-77",
    ]

    # 1. Sticky OS password field (first marked password, then "Show password" flips flag False).
    svc.observe_event(
        app_owner="ConnectWise",
        action_kind="type",
        control_id="pwd_box_1",
        field_value=canaries[0],
        is_password_field=True,
    )
    svc.observe_event(
        app_owner="ConnectWise",
        action_kind="type",
        control_id="pwd_box_1",
        field_value=canaries[1],
        is_password_field=False,  # Sticky veto must STILL drop it!
    )

    # 2. MFA OTP, SSN, API key, and patient name in window titles & fields.
    svc.observe_event(
        app_owner="ConnectWise",
        action_kind="type",
        window_title=f"Ticket #40219 - {canaries[5]} ({canaries[4]}) - ConnectWise",
        control_label=f"Chart: {canaries[5]}",
        field_value=canaries[2],
    )
    svc.observe_event(
        app_owner="ConnectWise",
        action_kind="type",
        control_label="SSN Field",
        field_value=canaries[3],
    )
    svc.observe_event(
        app_owner="PowerShell",
        action_kind="command",
        command_text=f"Unlock-ADAccount -Identity jsmith -Token {canaries[6]}",
    )

    # 3. Outside-VDI masked dots and auth modal veto.
    res_dots = svc.observe_event(
        app_owner="WindowsApp",
        action_kind="type",
        is_vdi_window=True,
        vdi_header_text="ConnectWise Ticket #40219",
        vdi_roi_text="••••••••",
        field_value=canaries[7],
    )
    assert res_dots["event"]["kind"] == "private_surface_skipped"

    res_auth = svc.observe_event(
        app_owner="WindowsApp",
        action_kind="click",
        is_vdi_window=True,
        vdi_header_text="Sign in to Microsoft Entra ID - Enter password",
        vdi_roi_text=canaries[7],
    )
    assert res_auth["event"]["kind"] == "private_surface_skipped"

    # 4. Non-allowlisted personal app produces only out_of_scope (no app name).
    res_oob = svc.observe_event(
        app_owner="PersonalBankApp",
        action_kind="click",
        window_title="Checking Account - $50,000",
    )
    assert res_oob["event"]["kind"] == "out_of_scope"
    assert "PersonalBankApp" not in str(res_oob["event"])

    # Scan EVERY byte on disk under tmp_path for ANY canary!
    all_disk_text = "\n".join(
        p.read_text(encoding="utf-8", errors="ignore") for p in tmp_path.rglob("*") if p.is_file()
    )
    for canary in canaries:
        assert canary not in all_disk_text, f"Canary leaked to disk: {canary}"


def test_outside_vdi_virtual_screen_segmentation_dataflow_and_motif_mining(tmp_path: Path) -> None:
    # Verify capture probe detects blank screen-capture-protection frames honestly.
    blocked = probe_vdi_capture([0, 0, 0, 0])
    assert blocked["capturable"] is False
    assert blocked["reason"] == "screen_capture_protection_detected"
    assert probe_vdi_capture([12, 180, 240])["capturable"] is True

    # Verify PowerShell & title abstraction.
    assert (
        abstract_command("Unlock-ADAccount -Identity jsmith") == "Unlock-ADAccount -Identity <ARG>"
    )
    assert abstract_window_title("Ticket #40219 - Printer offline - ConnectWise") == (
        "Ticket <TICKET_ID> - <SUBJECT> - ConnectWise"
    )

    svc = SemanticDiscoveryService(tmp_path)
    svc.set_policy(tier="L2_local_semantic", allowlist_apps=["WindowsApp"], min_repeats=3)

    # Simulate 3 repeated outside-VDI workflows across ConnectWise -> Entra ID with RAM dataflow.
    for i in range(3):
        email = f"user{i}@clientcorp.com"
        svc.observe_event(
            app_owner="WindowsApp",
            action_kind="click",
            is_vdi_window=True,
            vdi_header_text=f"ConnectWise - Ticket #{4000 + i}",
            vdi_roi_text="Open ticket",
            field_value=email,
        )
        e2 = svc.observe_event(
            app_owner="WindowsApp",
            action_kind="type",
            is_vdi_window=True,
            vdi_header_text="Microsoft Entra ID - Authentication methods",
            vdi_roi_text="Search user",
            field_value=email,
        )
        assert e2["event"]["virtual_screen"] == "EntraID:AuthMethods"
        assert e2["event"]["dataflow_edge"] == (
            "EntraID:AuthMethods.search_user <- ConnectWise:TicketDetail.open_ticket"
        )
        svc.observe_event(
            app_owner="WindowsApp",
            action_kind="click",
            is_vdi_window=True,
            vdi_header_text="Microsoft Entra ID - Authentication methods",
            vdi_roi_text="Require re-register multifactor authentication",
        )

    mined = svc.mine_repeated_workflows(min_repeats=3)
    assert mined["ok"] is True
    assert len(mined["proposals"]) >= 1
    top = mined["proposals"][0]
    assert top["occurrences"] == 3
    assert "ConnectWise:TicketDetail:click:open_ticket" in top["title"]
    assert "EntraID:AuthMethods:click:require_mfa_reregister" in top["title"]
    assert (
        "EntraID:AuthMethods.search_user <- ConnectWise:TicketDetail.open_ticket"
        in top["dataflow_edges"]
    )

    # Confirm zero raw emails ever hit disk!
    disk_log = (tmp_path / "discovery" / "events.jsonl").read_text(encoding="utf-8")
    assert "clientcorp.com" not in disk_log

    # Purge erases log cleanly.
    assert svc.purge_log()["purged"] is True
    assert svc.list_events()["total"] == 0
