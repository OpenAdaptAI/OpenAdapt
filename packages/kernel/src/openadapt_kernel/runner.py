"""Live CDP / Playwright runner for Draft-to-Commit, Verified Autopilot, and Self-Healing modes."""

from __future__ import annotations

import json
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, Sequence
from urllib.parse import urlsplit

from openadapt_kernel.aci import OnlineACICalibrator
from openadapt_kernel.app_cartridge import AppCartridge, evaluate_cartridge_ood_support
from openadapt_kernel.canonical import (
    DossierVariableSchema,
    tokenize_role_label,
    verify_semantic_slot_bindings,
)
from openadapt_kernel.copilot import PortalPack, mint_receipt
from openadapt_kernel.digital_twin import capture_zero_phi_digital_twin, self_heal_in_digital_twin
from openadapt_kernel.egress_guard import BijectiveSymbolCodec, EgressPolicy, LocalEgressGuard
from openadapt_kernel.fsm import compile_policy_rules_to_table, evaluate_pre_step_policy
from openadapt_kernel.interceptor import CommitInterceptor
from openadapt_kernel.ledger import (
    EpistemicArtifact,
    ObligationLedger,
    extract_dossier_facts,
    verify_completion_closure,
)
from openadapt_kernel.macro import (
    detect_opaque_visual_surfaces,
    observe_schema,
    stage_form,
)
from openadapt_kernel.oracles import verify_cross_tab_dom, verify_pdf_readback, verify_sqlite_ro
from openadapt_kernel.prepare import (
    PrepareCard,
    PrepareResumeResponse,
    UnresolvedSlot,
    resume_from_prepare_card,
)
from openadapt_kernel.probe import probe_before_click
from openadapt_kernel.registry import (
    portal_pack_from_dict,
    pull_verified_pack,
)

RunMode = Literal["draft", "autopilot"]


@dataclass
class RunResult:
    mode: RunMode
    outcome: str
    episode_id: str = ""
    staged_fields: Dict[str, str] = field(default_factory=dict)
    provenance_violations: List[str] = field(default_factory=list)
    commit_detected: bool = False
    readback_verified: bool = False
    receipt_path: Optional[str] = None
    reason: str = ""
    healed: bool = False
    published_pack_path: Optional[str] = None
    egress_ledger_entry_sha256: str = ""
    closure_passed: bool = False
    aci_alpha_t: Optional[float] = None
    aci_threshold: Optional[float] = None
    heal_proposed: bool = False
    uncertain_write: bool = False


_HEAL_PROPOSED = "self_heal_proposed_not_applied"
_ORIGIN_NOT_SIGNED = "autopilot_origin_not_signed"
_UNCERTAIN_WRITE = "uncertain_write_reconcile"
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin_tuple(value: str) -> Optional[tuple[str, str, int]]:
    """Return ``(scheme, host, port)`` for an http(s) URL, else ``None``.

    The port is explicit or the scheme default, so ``https://a`` and
    ``https://a:443`` are the same origin and ``http://a:8080`` is not
    ``http://a``. Anything that is not http or https (``about:blank``,
    ``data:``, ``file:``) has no origin here.
    """
    try:
        parts = urlsplit(str(value or "").strip())
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    return scheme, host, port if port is not None else _DEFAULT_PORTS[scheme]


def _origin_refusal(signed_origin: str, observed_url: str) -> str:
    """Return a refusal reason unless ``observed_url`` is on the signed origin."""
    signed = _origin_tuple(signed_origin)
    if signed is None:
        return f"{_ORIGIN_NOT_SIGNED}:pack_origin_invalid"
    if _origin_tuple(observed_url) != signed:
        return f"{_ORIGIN_NOT_SIGNED}:page_origin_mismatch"
    return ""


def _sign_terminal_receipt(
    ledger: ObligationLedger,
    pack_id: str,
    private_key_path: Optional[Path],
    receipt_out: Optional[Path],
    *,
    signing_key: Optional[bytes] = None,
    outcome_override: Optional[str] = None,
    include_plaintext_values: bool = False,
) -> Optional[str]:
    key_bytes = signing_key or (private_key_path.read_bytes() if private_key_path else None)
    if not key_bytes or not receipt_out:
        return None
    receipt = mint_receipt(
        ledger,
        pack_id,
        key_bytes,
        include_plaintext_values=include_plaintext_values,
        outcome_override=outcome_override,
    )
    receipt_out.parent.mkdir(parents=True, exist_ok=True)
    receipt_out.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return str(receipt_out)


def _load_portal_pack(path: Path) -> PortalPack:
    """Load a pack for draft mode, from a flat JSON pack or a signed envelope.

    No signature is checked here. Autopilot never uses this loader; it goes
    through :func:`_load_autopilot_pack`.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("pack"), dict) and "signature_b64" in data:
        data = data["pack"]
    return portal_pack_from_dict(data)


def _load_autopilot_pack(
    path: Path, trusted_public_key: Optional[bytes]
) -> tuple[Optional[PortalPack], str]:
    """Return the pack only if it is signed by the trusted key and promoted.

    Fails closed: any missing key, unsigned file, bad digest, bad signature,
    PII hit or stage other than VERIFIED_AUTOPILOT returns ``(None, reason)``.
    """
    if not trusted_public_key:
        return None, "autopilot_requires_trusted_pack_key"
    try:
        pack = pull_verified_pack(path, trusted_public_key)
    except Exception as exc:  # noqa: BLE001 - every failure must refuse autopilot
        return None, f"autopilot_pack_signature_invalid:{type(exc).__name__}:{exc}"
    if pack.stage != "VERIFIED_AUTOPILOT":
        return None, f"autopilot_pack_stage_not_verified:{pack.stage}"
    if _origin_tuple(pack.portal_origin) is None:
        return None, f"{_ORIGIN_NOT_SIGNED}:pack_origin_invalid"
    return pack, ""


def _compute_bindings(pack: PortalPack, dossier: Dict[str, str]) -> Dict[str, str]:
    bindings: Dict[str, str] = dict(pack.static_defaults)
    for target_field, source_key in pack.provenance_map.items():
        if source_key in dossier:
            bindings[target_field] = str(dossier[source_key])
    for fname in pack.variable_fields:
        if fname not in bindings and fname in dossier:
            bindings[fname] = str(dossier[fname])
    return bindings


def _verify_post_commit_readback(
    page: Any,
    expected_vars: Dict[str, str],
    *,
    sqlite_db_path: Optional[Path],
    sqlite_query: Optional[str],
    pdf_readback_path: Optional[Path],
    reload_active: bool = True,
    target_origin: Optional[str] = None,
) -> Any:
    if sqlite_db_path and sqlite_query:
        return verify_sqlite_ro(sqlite_db_path, sqlite_query, (), expected_vars)
    if pdf_readback_path:
        return verify_pdf_readback(pdf_readback_path, expected_vars)
    return verify_cross_tab_dom(
        page, expected_vars, reload_active=reload_active, target_origin=target_origin
    )


def _propose_twin_heal(
    page: Any,
    bindings: Dict[str, str],
    *,
    coding_agent_fn: Callable[..., str],
    structural_error: str,
    egress_ledger_path: Optional[Path],
    use_bijective_twin_symbols: bool = False,
) -> tuple[bool, str]:
    """Ask the coding agent for a repair inside the zero-PHI twin only.

    The repair is never replayed on the live page. Its selectors were never
    qualified, and the pack's signed VERIFIED_AUTOPILOT stage covers the pack
    as signed, not an in-memory repair, so applying it could click an
    unqualified control. The caller escalates and records the proposal.
    Returns ``(verified_in_twin, egress_ledger_entry_sha256)``.
    """
    symbol_codec = BijectiveSymbolCodec() if use_bijective_twin_symbols else None
    var_map = {f"${k}": str(v) for k, v in bindings.items()}
    egress_pol = EgressPolicy(allowed_var_keys=frozenset(var_map.keys()))
    twin = capture_zero_phi_digital_twin(page, policy=egress_pol, symbol_codec=symbol_codec)
    ledger_file = (
        Path(egress_ledger_path)
        if egress_ledger_path is not None
        else Path(tempfile.mkdtemp(prefix="oa_runner_egress_")) / "outbound_egress_ledger.jsonl"
    )
    guard = LocalEgressGuard(ledger_file, policy=egress_pol)
    with ThreadPoolExecutor(max_workers=1) as pool:
        heal_res = pool.submit(
            self_heal_in_digital_twin,
            twin,
            var_map,
            coding_agent_fn,
            egress_guard=guard,
            max_turns=3,
            structural_error=structural_error,
            symbol_codec=symbol_codec,
        ).result()
    return bool(heal_res.verified), heal_res.egress_ledger_entry_sha256


def run_portal_pack(
    *,
    pack_path: Path,
    dossier: Dict[str, str],
    mode: RunMode = "draft",
    url: Optional[str] = None,
    cdp_url: Optional[str] = None,
    commit_selector: Optional[str] = None,
    popup_trigger_selector: Optional[str] = None,
    popup_bindings: Optional[Dict[str, str]] = None,
    popup_submit_selector: Optional[str] = None,
    sqlite_db_path: Optional[Path] = None,
    sqlite_query: Optional[str] = None,
    pdf_readback_path: Optional[Path] = None,
    private_key_path: Optional[Path] = None,
    receipt_out: Optional[Path] = None,
    episode_id: Optional[str] = None,
    headless: bool = True,
    policy_specs: Optional[Sequence[Mapping[str, Any]]] = None,
    coding_agent_fn: Optional[Callable[..., str]] = None,
    prepare_handler: Optional[Callable[[PrepareCard], PrepareResumeResponse]] = None,
    egress_ledger_path: Optional[Path] = None,
    registry_dir: Optional[Path] = None,
    signing_key: Optional[bytes] = None,
    auto_publish_on_heal: bool = False,
    source_texts: Optional[Mapping[str, str]] = None,
    freetext_notes: str = "",
    post_commit_obligations: Optional[Sequence[str]] = None,
    allow_url_patterns: Sequence[str] = (),
    deny_url_patterns: Sequence[str] = (),
    observed_facts: Optional[Mapping[str, str]] = None,
    task_disposition: Optional[str] = None,
    max_steps: int = 20,
    strict_closed_world: bool = False,
    epistemic_artifacts: Sequence[EpistemicArtifact] = (),
    cartridge: Optional[AppCartridge] = None,
    use_bijective_twin_symbols: bool = False,
    visual_servo_click_fn: Optional[Callable[[Any, Dict[str, Any]], Any]] = None,
    settle_timeout_ms: int = 5000,
    aci_calibrator: Optional[OnlineACICalibrator] = None,
    include_plaintext_values: bool = False,
    trusted_pack_public_key: Optional[bytes] = None,
) -> RunResult:
    """Execute a PortalPack in Draft-to-Commit, Verified Autopilot, or Self-Healing mode.

    ``mode="autopilot"`` submits only when ``pack_path`` is a signed
    ``openadapt.kernel.pack/v1`` envelope that verifies against
    ``trusted_pack_public_key`` (Ed25519 public key PEM) and whose signed stage
    is ``VERIFIED_AUTOPILOT``. Otherwise the run returns ``ESCALATED`` before
    any browser work. Draft mode accepts flat or signed packs unverified, since
    it stops before the commit control.

    The signature also binds the run to ``pack.portal_origin``. Autopilot
    refuses with ``autopilot_origin_not_signed`` unless the page (and any
    popup it stages) has exactly that scheme, host and port: before the
    browser opens when ``url`` is elsewhere, after navigation or CDP attach,
    and again right before the commit click.

    Once the commit control is clicked the write may have landed, so every
    exit that does not end ``VERIFIED`` (including an exception after the
    click) adds an ``uncertain_write_reconcile`` obligation to the ledger and
    the signed receipt and sets ``RunResult.uncertain_write``.

    ``coding_agent_fn`` never repairs and commits within the same run. When
    staging fails or the commit control is blocked, the agent may propose a
    repair inside the zero-PHI twin; the run still returns ``ESCALATED`` with
    ``heal_proposed`` set and nothing clicked on the live page. When read-back
    refutes persistence after the commit click, the run escalates with
    ``readback_refuted_after_commit`` and records an uncertain write in the
    ledger; it never heals, re-clicks or re-submits.

    ``registry_dir`` and ``auto_publish_on_heal`` are accepted for
    compatibility but publish nothing: a run cannot promote its own pack.
    """
    if mode == "autopilot":
        verified_pack, refusal = _load_autopilot_pack(pack_path, trusted_pack_public_key)
        if verified_pack is None:
            return RunResult(mode=mode, outcome="ESCALATED", reason=refusal)
        pack = verified_pack
        # The signature approves one origin. Refuse a url elsewhere before the
        # browser loads it; the page origin is checked again after navigation.
        url_refusal = _origin_refusal(pack.portal_origin, url) if url else ""
        if url_refusal:
            return RunResult(mode=mode, outcome="ESCALATED", reason=url_refusal)
    elif mode == "draft":
        pack = _load_portal_pack(pack_path)
    else:
        return RunResult(mode=mode, outcome="ESCALATED", reason=f"unknown_run_mode:{mode}")

    from playwright.sync_api import sync_playwright

    working_dossier: Dict[str, str] = dict(dossier)
    required_params = [k for k in pack.variable_fields if k not in pack.static_defaults]

    if cartridge is not None:
        ood = evaluate_cartridge_ood_support(cartridge, observed_facts or working_dossier)
        if ood.requires_prepare and mode == "autopilot" and prepare_handler is None:
            return RunResult(
                mode=mode,
                outcome="PREPARE_REQUIRED",
                reason="ood_unseen_feature_value",
            )

    # 1. Step-0 Policy Gate + PREPARE_ASK resume loop (0 writes before approval)
    if policy_specs is not None or prepare_handler is not None:
        policy_table = None
        if policy_specs is not None:
            policy_table, _ = compile_policy_rules_to_table(policy_specs)
        step0 = evaluate_pre_step_policy(
            stage="step_0",
            required_params=required_params,
            dossier=working_dossier,
            policy_table=policy_table,
            observed_facts=observed_facts,
            task_disposition=task_disposition,
        )
        if step0.action in ("REFUSE", "VETO"):
            return RunResult(
                mode=mode,
                outcome="REFUSED",
                reason=step0.reason or "step0_policy_refused",
            )
        if step0.action == "PREPARE_ASK":
            missing = list(step0.missing_params) if step0.missing_params else [
                p for p in required_params if not str(working_dossier.get(p, "")).strip()
            ]
            card = PrepareCard(
                card_id=f"prepare-{episode_id}",
                portal_origin=pack.portal_origin,
                staged_bindings={},
                unresolved_slots=[
                    UnresolvedSlot(
                        control_idx=i,
                        control_label=p,
                        reason="missing_required_param",
                        candidate_vars=(p,),
                    )
                    for i, p in enumerate(missing)
                ],
            )
            if prepare_handler is None:
                return RunResult(
                    mode=mode,
                    outcome="PREPARE_REQUIRED",
                    reason=step0.reason or "missing_required_params",
                )
            resp = prepare_handler(card)
            resume_res = resume_from_prepare_card(
                card,
                resp,
                working_dossier,
                required_params=required_params,
            )
            if resume_res.status != "RESUME":
                return RunResult(
                    mode=mode,
                    outcome="HALTED",
                    reason=resume_res.reason or "prepare_halted",
                )
            working_dossier = dict(resume_res.updated_dossier)

    # 2. Pre-Navigation Policy Gate
    if url and (allow_url_patterns or deny_url_patterns):
        nav_res = evaluate_pre_step_policy(
            stage="pre_navigation",
            target_url=url,
            allow_patterns=allow_url_patterns,
            deny_patterns=deny_url_patterns,
        )
        if nav_res.action != "ALLOW":
            return RunResult(
                mode=mode,
                outcome="REFUSED",
                reason=nav_res.reason or "pre_navigation_blocked",
            )

    bindings = _compute_bindings(pack, working_dossier)
    opaque_fields = sorted(pack.provenance_map.keys())
    calibrator = aci_calibrator if aci_calibrator is not None else OnlineACICalibrator()

    ledger = ObligationLedger(episode_id=episode_id)
    ep_id = ledger.episode_id
    ledger.add_obligation("primary_commit", f"Execute {pack.pack_id}", target_system=pack.portal_origin)
    for k, v in working_dossier.items():
        ledger.record_ssa_literal(k, str(v), source_window="dossier", turn=0)

    interceptor = CommitInterceptor()
    # Set just before the commit click. From then on the write may have landed,
    # so every exit that is not VERIFIED records an uncertain write (in _finish).
    commit_clicked = [False]

    def _finish(
        outcome: str,
        *,
        staged_fields: Optional[Dict[str, str]] = None,
        provenance_violations: Optional[List[str]] = None,
        commit_detected: bool = False,
        readback_verified: bool = False,
        reason: str = "",
        receipt_outcome: Optional[str] = None,
        with_aci: bool = False,
        healed: bool = False,
        published_pack_path: Optional[str] = None,
        egress_ledger_entry_sha256: str = "",
        closure_passed: bool = False,
        heal_proposed: bool = False,
    ) -> RunResult:
        uncertain_write = commit_clicked[0] and outcome != "VERIFIED"
        if uncertain_write and _UNCERTAIN_WRITE not in ledger.obligations:
            ledger.add_obligation(
                _UNCERTAIN_WRITE,
                f"Commit was clicked but the run ended {outcome} ({reason}). The write "
                "may have landed; reconcile with the system of record before any retry.",
                target_system=pack.portal_origin,
            )
        rpath = _sign_terminal_receipt(
            ledger,
            pack.pack_id,
            private_key_path,
            receipt_out,
            signing_key=signing_key,
            outcome_override=receipt_outcome,
            include_plaintext_values=include_plaintext_values,
        )
        return RunResult(
            mode=mode,
            outcome=outcome,
            episode_id=ep_id,
            staged_fields=staged_fields or {},
            provenance_violations=provenance_violations or [],
            commit_detected=commit_detected,
            readback_verified=readback_verified,
            receipt_path=rpath,
            reason=reason,
            healed=healed,
            published_pack_path=published_pack_path,
            egress_ledger_entry_sha256=egress_ledger_entry_sha256,
            closure_passed=closure_passed,
            aci_alpha_t=calibrator.alpha_t if with_aci else None,
            aci_threshold=calibrator.threshold() if with_aci else None,
            heal_proposed=heal_proposed,
            uncertain_write=uncertain_write,
        )

    def _refuse_off_origin(target: Any, staged_fields: Optional[Dict[str, str]] = None) -> Optional[RunResult]:
        """In autopilot, refuse unless ``target`` is on the signed pack origin."""
        if mode != "autopilot":
            return None
        refusal = _origin_refusal(pack.portal_origin, str(getattr(target, "url", "") or ""))
        if not refusal:
            return None
        ledger.finalize("error", dirty_fields=list(interceptor.dirty_fields.keys()), error_detail=refusal)
        return _finish("ESCALATED", staged_fields=staged_fields, reason=refusal)

    with sync_playwright() as pw:
        if cdp_url:
            browser = pw.chromium.connect_over_cdp(cdp_url)
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            close_browser = False
        else:
            browser = pw.chromium.launch(headless=headless)
            page = browser.new_page()
            close_browser = True

        try:
            interceptor.attach_playwright_page(page)
            if url:
                page.goto(url, wait_until="domcontentloaded")
            # After navigation, redirects or CDP attach: stage nothing on a page
            # the pack signature does not cover.
            off_origin = _refuse_off_origin(page)
            if off_origin is not None:
                return off_origin

            init_controls = observe_schema(page)
            opaque = detect_opaque_visual_surfaces(page)
            if opaque.get("requires_visual_grounding") and len(init_controls) == 0:
                if visual_servo_click_fn is not None:
                    visual_servo_click_fn(page, opaque["surfaces"][0])
                    init_controls = observe_schema(page)
                    if len(init_controls) == 0:
                        return _finish(
                            "VISUAL_SERVO_EXECUTED",
                            reason="opaque_visual_surface_servo_invoked",
                        )
                else:
                    return _finish(
                        "ESCALATED",
                        reason="opaque_visual_surface_requires_servo",
                    )

            # Optional semantic slot guard when policy/prepare pipeline is enabled
            if policy_specs is not None or prepare_handler is not None:
                controls = init_controls
                if controls and bindings:
                    schemas = {
                        k: DossierVariableSchema(var_name=k, field_type="casefold_ws", role_tokens=tokenize_role_label(k))
                        for k in bindings
                    }
                    slot_map: Dict[int, str] = {}
                    for ctrl in controls:
                        for key in bindings:
                            if key.lower() in (ctrl.name.lower(), ctrl.element_id.lower()):
                                slot_map[ctrl.control_index] = key
                                break
                    if slot_map:
                        sem_rep = verify_semantic_slot_bindings(slot_map, schemas, controls)
                        if any(v.status == "TYPE_MISMATCH" for v in sem_rep.verdicts):
                            return _finish(
                                "ESCALATED",
                                reason="semantic_slot_type_mismatch",
                            )

            target_origin = pack.portal_origin or str(getattr(page, "url", "") or "")
            expected_vars = {k: bindings[k] for k in pack.variable_fields if k in bindings}
            pre_present = False
            if not sqlite_db_path and not pdf_readback_path and expected_vars:
                pre_present = verify_cross_tab_dom(
                    page, expected_vars, reload_active=False, target_origin=target_origin
                ).verified

            staged = stage_form(
                page,
                bindings,
                ledger=ledger,
                opaque_fields=opaque_fields,
                interceptor=interceptor,
            )
            if staged.provenance_violations:
                ledger.finalize("error", error_detail="ssa_provenance_violation")
                return _finish(
                    "ESCALATED",
                    provenance_violations=[f"{v.field_name}: {v.reason}" for v in staged.provenance_violations],
                    reason="ssa_provenance_violation",
                )

            egress_entry_sha = ""

            if not staged.ok:
                heal_proposed = False
                if coding_agent_fn is not None and mode == "autopilot":
                    heal_proposed, egress_entry_sha = _propose_twin_heal(
                        page,
                        bindings,
                        coding_agent_fn=coding_agent_fn,
                        structural_error=f"stage_failed:{staged.unmatched}",
                        egress_ledger_path=egress_ledger_path,
                        use_bijective_twin_symbols=use_bijective_twin_symbols,
                    )
                ledger.finalize("error", dirty_fields=list(interceptor.dirty_fields.keys()), error_detail="stage_mismatch")
                stage_reason = f"stage_failed(unmatched={staged.unmatched}, mismatched={staged.mismatched})"
                return _finish(
                    "ESCALATED",
                    staged_fields=staged.staged,
                    reason=f"{stage_reason};{_HEAL_PROPOSED}" if heal_proposed else stage_reason,
                    egress_ledger_entry_sha256=egress_entry_sha,
                    heal_proposed=heal_proposed,
                )

            # Optional child popup workflow
            if popup_trigger_selector and popup_bindings:
                with page.expect_popup(timeout=5000) as pop_info:
                    page.locator(popup_trigger_selector).first.click()
                popup_page = pop_info.value
                popup_page.wait_for_load_state("domcontentloaded")
                off_origin = _refuse_off_origin(popup_page, staged.staged)
                if off_origin is not None:
                    return off_origin
                pop_staged = stage_form(
                    popup_page,
                    popup_bindings,
                    ledger=ledger,
                    opaque_fields=opaque_fields,
                    interceptor=interceptor,
                )
                if not pop_staged.ok:
                    ledger.finalize("error", dirty_fields=list(interceptor.dirty_fields.keys()), error_detail="popup_stage_failed")
                    return _finish(
                        "ESCALATED",
                        staged_fields={**staged.staged, **pop_staged.staged},
                        reason="popup_stage_failed",
                    )
                staged.staged.update(pop_staged.staged)
                if popup_submit_selector:
                    try:
                        popup_page.locator(popup_submit_selector).first.click()
                    except Exception as exc:
                        # A popup submit control that synchronously calls window.close()
                        # can close the target before Playwright receives the CDP click ack.
                        if not (popup_page.is_closed() and "closed" in str(exc).lower()):
                            raise
                    page.wait_for_timeout(200)

            if mode == "draft":
                return _finish(
                    "READY_FOR_HUMAN_COMMIT",
                    staged_fields=staged.staged,
                    reason="draft_staged_awaiting_operator_submit",
                    receipt_outcome="PREPARE_REQUIRED",
                )

            if not commit_selector:
                ledger.finalize("error", dirty_fields=list(interceptor.dirty_fields.keys()), error_detail="missing_commit_selector")
                return _finish("ESCALATED", staged_fields=staged.staged, reason="autopilot_requires_commit_selector")

            probe = probe_before_click(page, commit_selector)
            if not probe.safe_to_click or not probe.focus_responded:
                detail = f"commit_control_blocked:{probe.reason}"
                if probe.top_blocker:
                    detail = f"{detail}({probe.top_blocker})"
                heal_proposed = False
                if coding_agent_fn is not None:
                    heal_proposed, egress_entry_sha = _propose_twin_heal(
                        page,
                        bindings,
                        coding_agent_fn=coding_agent_fn,
                        structural_error=detail,
                        egress_ledger_path=egress_ledger_path,
                        use_bijective_twin_symbols=use_bijective_twin_symbols,
                    )
                ledger.finalize("error", dirty_fields=list(interceptor.dirty_fields.keys()), error_detail=detail)
                return _finish(
                    "ESCALATED",
                    staged_fields=staged.staged,
                    reason=f"{detail};{_HEAL_PROPOSED}" if heal_proposed else detail,
                    egress_ledger_entry_sha256=egress_entry_sha,
                    heal_proposed=heal_proposed,
                )

            off_origin = _refuse_off_origin(page, staged.staged)
            if off_origin is not None:
                return off_origin

            interceptor.begin_step()
            commit_clicked[0] = True
            page.locator(commit_selector).first.click()
            interceptor.wait_for_commit_settle(
                page, target_origin=target_origin, timeout_ms=settle_timeout_ms
            )
            has_2xx_mut = interceptor.has_target_origin_2xx_mutation(target_origin)

            # Independent post-commit read-back (SQLite RO -> PDF stream -> target-origin DOM)
            verdict = _verify_post_commit_readback(
                page,
                expected_vars,
                sqlite_db_path=sqlite_db_path,
                sqlite_query=sqlite_query,
                pdf_readback_path=pdf_readback_path,
                reload_active=True,
                target_origin=target_origin,
            )

            has_transition = (not pre_present) and verdict.verified
            commit_confirmed = has_2xx_mut or has_transition

            # Online ACI update from Level-2/3 read-back ground truth Y_t
            anomaly_score = 0.0 if (has_2xx_mut and probe.focus_responded) else (1.0 if has_transition else 3.0)
            flagged = calibrator.should_flag(anomaly_score)
            realized_error = flagged != (not (verdict.verified and commit_confirmed))
            calibrator.update_from_readback(anomaly_score, realized_error=realized_error)

            if not commit_confirmed:
                ledger.finalize("error", dirty_fields=list(interceptor.dirty_fields.keys()), error_detail="commit_not_observed")
                return _finish(
                    "ESCALATED",
                    staged_fields=staged.staged,
                    commit_detected=False,
                    readback_verified=verdict.verified,
                    reason="commit_not_observed",
                    egress_ledger_entry_sha256=egress_entry_sha,
                    with_aci=True,
                )

            if not verdict.verified:
                # The commit click may have landed. Never heal, re-click or
                # re-submit here: a second write could duplicate the first.
                # _finish records the uncertain write so it is reconciled.
                ledger.finalize(
                    "error",
                    dirty_fields=list(interceptor.dirty_fields.keys()),
                    error_detail="readback_refuted_after_commit",
                )
                return _finish(
                    "ESCALATED",
                    staged_fields=staged.staged,
                    commit_detected=commit_confirmed,
                    readback_verified=False,
                    reason="readback_refuted_after_commit",
                    egress_ledger_entry_sha256=egress_entry_sha,
                    with_aci=True,
                )

            interceptor.clear_dirty_fields()
            ledger.mark_committed("primary_commit", verdict.to_proof())

            # 4. Completion Closure & Fact Coverage before minting signed receipt
            extracted_facts = extract_dossier_facts(source_texts) if source_texts else ()
            has_oracle_proof = bool(verdict.verified and (sqlite_db_path or pdf_readback_path or expected_vars))
            closure = verify_completion_closure(
                ledger,
                step_idx=1,
                max_steps=max_steps,
                required_dossier_keys=list(expected_vars.keys()),
                readback_values=expected_vars,
                dossier_values=working_dossier,
                post_commit_obligations=list(post_commit_obligations or ()),
                freetext_notes=freetext_notes,
                extracted_facts=extracted_facts,
                epistemic_artifacts=epistemic_artifacts,
                require_positive_oracle_proof=strict_closed_world,
                has_independent_oracle_proof=has_oracle_proof,
            )
            if not closure.allowed and (
                strict_closed_world
                or epistemic_artifacts
                or source_texts is not None
                or freetext_notes
                or post_commit_obligations
            ):
                ledger.finalize("error", dirty_fields=list(interceptor.dirty_fields.keys()), error_detail="completion_closure_failed")
                return _finish(
                    closure.decision or "ESCALATED",
                    staged_fields=staged.staged,
                    commit_detected=commit_confirmed,
                    readback_verified=True,
                    reason=f"completion_closure_failed:{closure.reason}",
                    egress_ledger_entry_sha256=egress_entry_sha,
                    closure_passed=False,
                    with_aci=True,
                )

            decision = ledger.finalize("done", dirty_fields=list(interceptor.dirty_fields.keys()))
            return _finish(
                decision.outcome,
                staged_fields=staged.staged,
                commit_detected=commit_confirmed,
                readback_verified=True,
                reason=decision.reason,
                egress_ledger_entry_sha256=egress_entry_sha,
                closure_passed=closure.allowed,
                with_aci=True,
            )
        except Exception as exc:
            if not commit_clicked[0]:
                raise
            # A failure after the click cannot show the write did not land.
            detail = f"post_commit_error:{type(exc).__name__}"
            ledger.finalize("error", dirty_fields=list(interceptor.dirty_fields.keys()), error_detail=detail)
            return _finish("ESCALATED", reason=detail)
        finally:
            if close_browser:
                browser.close()


def format_run_result_json(result: RunResult) -> str:
    return json.dumps(asdict(result), indent=2)
