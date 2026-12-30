"""Multi-vertical tests for openadapt_verify.commons_bridge -> real Flow UiReadbackSpec & Effects."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from pydantic import ValidationError

from openadapt_verify.commons_bridge import (
    CommonsContract,
    build_commons_verifier,
    compile_from_lookup_proposal,
    compile_to_effects,
    compile_to_ui_readback_spec,
    map_flow_verdict_to_commons,
    validate_commons_contract,
)


def _openemr_healthcare_contract() -> dict[str, Any]:
    return {
        "schema_version": "commons.operation_contract/2.0",
        "contract_id": "openemr-patient-encounter-v2",
        "vertical": "healthcare-ehr",
        "operation": "create_record",
        "description": "Verify a saved patient encounter in OpenEMR via separate-session readback.",
        "expected_count": 1,
        "identity": {
            "selector": "#patient-mrn",
            "value": "MRN-2026-4410",
            "field": "patient_id",
        },
        "fields": {
            "visit_type": {
                "selector": ".encounter-type",
                "expected": "Follow-up",
                "casefold": True,
            },
            "visit_date": {
                "selector": ".encounter-date",
                "date_format": "%m/%d/%Y",
                "expected": "2026-12-15",
            },
            "provider": {"selector": ".encounter-provider", "expected": "Dr. Patel"},
        },
        "web": {
            "record_url": "https://ehr.example.invalid/encounters/{patient_id}",
            "url_params": {"patient_id": "MRN-2026-4410"},
            "sign_in": {
                "url": "https://ehr.example.invalid/login",
                "post_url": "https://ehr.example.invalid/login",
                "username_selector": "#authUser",
                "password_selector": "#clearPass",
                "submit_selector": "#login-button",
                "signed_in_selector": ".ehr-nav",
                "username_env": "OPENEMR_READBACK_USER",
                "password_env": "OPENEMR_READBACK_PASS",
            },
            "ready_selector": ".encounter-list",
            "row_selector": "tr.encounter-row",
            "empty_selector": ".no-encounters",
            "index_lag_s": 0.0,
        },
    }


def _erp_invoice_contract() -> dict[str, Any]:
    return {
        "schema_version": "commons.operation_contract/2.0",
        "contract_id": "erp-vendor-bill-v2",
        "vertical": "finance-erp",
        "operation": "create_record",
        "expected_count": 1,
        "identity": {
            "selector": 'div[name="ref"] input',
            "value": "INV-2026-8841",
            "field": "invoice_number",
        },
        "fields": {
            "total_amount": {
                "selector": 'span[name="amount_total"]',
                "expected": "1425.50",
            },
            "status": {
                "selector": 'div[name="state"] .o_arrow_button_current',
                "expected": "Draft",
            },
        },
        "web": {
            "record_url": "http://127.0.0.1:19202/web#id={bill_id}&model=account.move&view_type=form",
            "url_params": {"bill_id": "42"},
            "sign_in": {
                "url": "http://127.0.0.1:19202/web/login",
                "post_url": "http://127.0.0.1:19202/web/login",
                "username_selector": 'input[name="login"]',
                "password_selector": 'input[name="password"]',
                "submit_selector": 'button[type="submit"]',
                "signed_in_selector": ".o_main_navbar",
                "username_env": "ODOO_READBACK_USER",
                "password_env": "ODOO_READBACK_PASS",
            },
            "ready_selector": ".o_form_view",
            "row_selector": ".o_form_sheet",
            "index_lag_s": 0.0,
        },
    }


def _insurance_claim_contract() -> dict[str, Any]:
    return {
        "schema_version": "commons.operation_contract/2.0",
        "contract_id": "payer-claim-approval-v2",
        "vertical": "insurance-claims",
        "operation": "approve_or_transition",
        "expected_count": 1,
        "identity": {
            "selector": "[data-testid=claim-id]",
            "value": "CLM-99201",
            "field": "claim_id",
        },
        "fields": {
            "adjudication_status": {
                "selector": "[data-testid=claim-status]",
                "expected": "Approved",
            },
            "approved_amount": {
                "selector": "[data-testid=approved-amt]",
                "expected": "380.00",
            },
        },
    }


class TestCommonsFlowUnifiedBridge(unittest.TestCase):
    def test_compiles_to_real_validated_flow_ui_readback_spec_across_verticals(
        self,
    ) -> None:
        from openadapt_flow.runtime.effects.ui_readback import UiReadbackSpec

        for raw in (_openemr_healthcare_contract(), _erp_invoice_contract()):
            spec = compile_to_ui_readback_spec(raw)
            self.assertIsInstance(spec, UiReadbackSpec)
            # Round-trip through real Pydantic extra='forbid' validation
            revalidated = UiReadbackSpec.model_validate(spec.model_dump())
            self.assertEqual(revalidated.record_url, raw["web"]["record_url"])
            self.assertEqual(revalidated.read_post_paths, [])
            # Build real SeparateSessionReadbackVerifier (no browser launched yet)
            test_env = {
                raw["web"]["sign_in"]["username_env"]: "verifier_user",
                raw["web"]["sign_in"]["password_env"]: "verifier_pass",
            }
            verifier = build_commons_verifier(raw, environ=test_env)
            self.assertIsNotNone(verifier)

    def test_compiles_to_real_substrate_neutral_flow_effects(self) -> None:
        from openadapt_flow.runtime.effects.effect import Effect, EffectKind

        # Insurance contract has NO web surface — still compiles to substrate-neutral Effects
        # (for desktop_readback over RDP/Citrix, REST, or FHIR)
        effects = compile_to_effects(_insurance_claim_contract())
        self.assertEqual(len(effects), 3)
        self.assertTrue(all(isinstance(e, Effect) for e in effects))
        self.assertEqual(effects[0].kind, EffectKind.RECORD_WRITTEN)
        self.assertEqual(effects[0].expected_count, 1)
        self.assertEqual(effects[1].kind, EffectKind.FIELD_EQUALS)
        self.assertEqual(effects[1].field, "adjudication_status")
        self.assertEqual(effects[2].field, "approved_amount")

    def test_rejects_unknown_keys_and_empty_fields_strictly(self) -> None:
        bad = _insurance_claim_contract()
        bad["expected_lineitems"] = []  # typo must be rejected, never silently ignored
        with self.assertRaises(ValidationError):
            validate_commons_contract(bad)

        empty_fields = _insurance_claim_contract()
        empty_fields["fields"] = {}
        with self.assertRaises(ValidationError):
            validate_commons_contract(empty_fields)

    def test_maps_flow_verdicts_to_commons_three_way_verdict(self) -> None:
        from openadapt_flow.runtime.effects.effect import (
            EffectKind,
            EffectVerdict,
            Verdict,
        )

        contract = validate_commons_contract(_openemr_healthcare_contract())
        confirmed = [
            EffectVerdict(
                kind=EffectKind.RECORD_WRITTEN,
                verdict=Verdict.CONFIRMED,
                reason="row matched",
            ),
            EffectVerdict(
                kind=EffectKind.FIELD_EQUALS,
                verdict=Verdict.CONFIRMED,
                reason="field matched",
            ),
        ]
        v_ok = map_flow_verdict_to_commons(confirmed, contract=contract)
        self.assertEqual(v_ok["verdict"], "verified")
        self.assertFalse(v_ok["needs_second_opinion"])
        self.assertEqual(v_ok["vertical"], "healthcare-ehr")

        refuted = [
            EffectVerdict(
                kind=EffectKind.RECORD_WRITTEN,
                verdict=Verdict.CONFIRMED,
                reason="row matched",
            ),
            EffectVerdict(
                kind=EffectKind.FIELD_EQUALS,
                verdict=Verdict.REFUTED,
                reason="visit_type mismatch",
            ),
        ]
        v_bad = map_flow_verdict_to_commons(refuted, contract=contract)
        self.assertEqual(v_bad["verdict"], "wrong")
        self.assertFalse(v_bad["needs_second_opinion"])

        indet = [
            EffectVerdict(
                kind=EffectKind.RECORD_WRITTEN,
                verdict=Verdict.CONFIRMED,
                reason="row matched",
            ),
            EffectVerdict(
                kind=EffectKind.FIELD_EQUALS,
                verdict=Verdict.INDETERMINATE,
                reason="page unreachable",
            ),
        ]
        v_unc = map_flow_verdict_to_commons(indet, contract=contract)
        self.assertEqual(v_unc["verdict"], "undecided")
        self.assertTrue(v_unc["needs_second_opinion"])

    def test_teach_by_demo_lookup_detect_proposal_compiles_to_draft_contract(
        self,
    ) -> None:
        proposal = {
            "search_text": "MRN-2026-4410",
            "checks": [
                {"label": "Visit type", "param": "visit_type", "expected": "Follow-up"},
                {"label": "Provider", "param": "provider", "expected": "Dr. Patel"},
            ],
        }
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "check.proposed.json"
            p.write_text(json.dumps(proposal), encoding="utf-8")
            draft = compile_from_lookup_proposal(
                p, contract_id="demo-openemr-1", vertical="healthcare-ehr"
            )
            self.assertIsInstance(draft, CommonsContract)
            self.assertTrue(draft.needs_operator_confirmation)
            self.assertEqual(draft.identity.value, "MRN-2026-4410")
            self.assertEqual(set(draft.fields.keys()), {"visit_type", "provider"})
            # Draft immediately compiles into Flow Effects (zero hand-written CSS needed)
            effects = compile_to_effects(draft)
            self.assertEqual(len(effects), 3)


if __name__ == "__main__":
    unittest.main()
