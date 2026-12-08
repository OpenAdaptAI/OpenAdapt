"""Policy engine: lint reports coverage gaps, certify enforces a policy
(fails a bundle with unarmed clicks under a strict policy, passes a clean one),
and the shipped example policies parse.
"""

from __future__ import annotations

import re

import pytest

from openadapt_flow.ir import (
    ActionKind,
    Anchor,
    ApiBinding,
    ApiIdentityBinding,
    Postcondition,
    PostconditionKind,
    Step,
    StructuralLocator,
    Workflow,
)
from openadapt_flow.policy import (
    Policy,
    builtin_policy_names,
    evaluate_policy,
    executable_actuation_paths,
    is_identity_armed,
    is_vacuous,
    lint_workflow,
    load_policy,
    policy_contract_sha256,
    step_confidence,
)
from openadapt_flow.runtime.effects import Effect, EffectKind, ValueExpr

_PC = [Postcondition(kind=PostconditionKind.TEXT_PRESENT, text="Saved OK")]


def test_api_unavailable_policy_defaults_to_gui_and_can_declare_api_only() -> None:
    effect = Effect(kind=EffectKind.RECORD_WRITTEN, match={"id": "1"})
    step = Step(
        id="save",
        intent="save",
        action=ActionKind.KEY,
        effects=[effect],
        api_binding=ApiBinding(url_template="/save", effects=[effect]),
    )

    assert step.api_binding is not None
    assert step.api_binding.on_unavailable == "gui"
    assert executable_actuation_paths(step) == ("gui", "api")

    payload = step.api_binding.model_dump(mode="json")
    payload["on_unavailable"] = "halt"
    step.api_binding = ApiBinding.model_validate(payload)
    assert executable_actuation_paths(step) == ("api",)


def test_strict_policy_accepts_api_only_identity_effect_without_gui_contracts() -> None:
    effect = Effect(
        kind=EffectKind.RECORD_WRITTEN,
        match={"record_id": ValueExpr(param="record_id")},
        idempotency_key=ValueExpr(param="record_id"),
        risk="irreversible",
    )
    step = Step(
        id="save",
        intent="save",
        action=ActionKind.KEY,
        key="Enter",
        risk="irreversible",
        api_binding=ApiBinding(
            url_template="/records/{record_id}",
            on_unavailable="halt",
            effects=[effect],
            identity=[
                ApiIdentityBinding(
                    key="record_id",
                    param="record_id",
                    effect_field="record_id",
                    request_pointers=["/url/record_id"],
                )
            ],
        ),
    )
    workflow = Workflow(name="api-only", params={"record_id": "r1"}, steps=[step])

    report = evaluate_policy(workflow, load_policy("clinical-write"))

    assert report.passed, report.render()


def _click(
    step_id: str,
    intent: str,
    *,
    ocr: str | None = "Button",
    armed: bool = True,
    risk: str = "reversible",
    expect=None,
) -> Step:
    return Step(
        id=step_id,
        intent=intent,
        action=ActionKind.CLICK,
        risk=risk,
        anchor=Anchor(
            template=f"{step_id}.png",
            region=(0, 0, 10, 10),
            click_point=(5, 5),
            ocr_text=ocr,
            context_text="Row 42 Jane Doe" if armed else None,
        ),
        identity_armed=armed,
        identity_unarmed_reason=None if armed else "no readable row band",
        expect=list(expect) if expect is not None else list(_PC),
    )


def _clean_workflow() -> Workflow:
    """Every click armed and verified; the save step irreversible + verified."""
    return Workflow(
        name="clean",
        steps=[
            _click("step_000", "click 'Open chart'", ocr="Open"),
            _click(
                "step_001",
                "click 'Save'",
                ocr="Save",
                risk="irreversible",
                expect=_PC,
            ),
        ],
    )


def _gappy_workflow() -> Workflow:
    """An unarmed navigation click and an unarmed, vacuous irreversible save."""
    return Workflow(
        name="gappy",
        steps=[
            _click("step_000", "click 'Belford, Phil'", ocr="Belford", armed=False),
            _click(
                "step_001",
                "click 'Save as new message'",
                ocr="Save",
                armed=False,
                risk="irreversible",
                expect=[],  # vacuous
            ),
        ],
    )


# --- lint -------------------------------------------------------------------


class TestLint:
    def test_clean_workflow_has_no_errors(self):
        report = lint_workflow(_clean_workflow())
        assert report.counts()["error"] == 0
        assert report.max_severity in ("info", "warn")

    def test_reports_unarmed_and_vacuous_gaps(self):
        report = lint_workflow(_gappy_workflow())
        codes = {(f.code, f.step_id) for f in report.findings}
        # unarmed navigation click (reversible -> warn)
        assert ("unarmed_click", "step_000") in codes
        # unarmed IRREVERSIBLE save -> error
        assert ("unarmed_click", "step_001") in codes
        # vacuous IRREVERSIBLE save -> error
        assert ("vacuous_postcondition", "step_001") in codes
        # a gap on an irreversible step escalates to error
        assert report.counts()["error"] >= 1
        assert report.max_severity == "error"

    def test_under_classified_risk_flagged(self):
        # A write-shaped label left reversible (e.g. a pre-auto-classify bundle).
        wf = Workflow(
            name="old",
            steps=[
                _click("step_000", "click 'Submit'", ocr="Submit", risk="reversible")
            ],
        )
        report = lint_workflow(wf)
        assert any(f.code == "under_classified_risk" for f in report.findings)

    def test_render_is_stringy(self):
        assert "lint" in lint_workflow(_gappy_workflow()).render()


# --- certify ----------------------------------------------------------------


STRICT = Policy(
    name="strict",
    prohibit_unarmed_clicks=True,
    prohibit_vacuous_postconditions=True,
    require_identity_for=["entity_navigation", "write"],
    require_effect_verification_for=["write", "save", "submit"],
    max_unverified_steps=0,
    require_human_approval_below_confidence=0.8,
)


class TestCertify:
    def test_ambiguous_risk_requires_review_under_every_policy(self) -> None:
        step = _click("step_000", "click recorded visual target", ocr=None)
        step.risk_review_required = True
        step.risk_explanation = "unlabelled pointer control"
        workflow = Workflow(name="risk-review", steps=[step])

        assert not evaluate_policy(workflow, Policy(name="empty")).passed
        assert any(
            finding.code == "risk_review_required"
            for finding in lint_workflow(workflow).findings
        )

    def test_parameterized_type_has_intrinsic_input_verification(self):
        step = Step(
            id="step_000",
            intent="type <note>",
            action=ActionKind.TYPE,
            text="synthetic",
            param="note",
        )
        assert not is_vacuous(step)

    def test_legacy_identifier_crop_is_identity_armed(self):
        step = _click("step_000", "click 'Remote row'", armed=False)
        step.identity_armed = None
        assert step.anchor is not None
        step.anchor.identifier_crop = "templates/identifiers/step_000.png"
        assert is_identity_armed(step)

    def test_identity_audit_flag_cannot_replace_retained_evidence(self):
        step = _click("step_000", "click 'Remote row'", armed=False)
        step.identity_armed = True
        assert not is_identity_armed(step)

    def test_strict_fails_bundle_with_unarmed_clicks(self):
        report = evaluate_policy(_gappy_workflow(), STRICT)
        assert not report.passed
        rules = {v.rule for v in report.violations}
        assert "prohibit_unarmed_clicks" in rules
        assert "prohibit_vacuous_postconditions" in rules
        assert "require_effect_verification_for" in rules
        assert "max_unverified_steps" in rules
        # every violation names the (or a) offending step where applicable
        assert any(v.step_id == "step_001" for v in report.violations)

    def test_strict_passes_clean_bundle(self):
        report = evaluate_policy(_clean_workflow(), STRICT)
        assert report.passed, report.render()
        assert report.violations == []

    def test_bare_policy_asserts_nothing(self):
        # A rule-less policy passes even a gappy bundle (all rules opt-in).
        report = evaluate_policy(_gappy_workflow(), Policy(name="empty"))
        assert report.passed

    def test_prohibit_unarmed_only_flags_unarmed(self):
        pol = Policy(name="p", prohibit_unarmed_clicks=True)
        clean = evaluate_policy(_clean_workflow(), pol)
        gappy = evaluate_policy(_gappy_workflow(), pol)
        assert clean.passed
        assert not gappy.passed

    def test_human_approval_rule_flags_low_confidence(self):
        # A template-only click (no ocr, no identity) scores 0.5 < 0.8.
        thin = Step(
            id="step_000",
            intent="click at (5, 5)",
            action=ActionKind.CLICK,
            anchor=Anchor(template="t.png", region=(0, 0, 10, 10), click_point=(5, 5)),
        )
        assert step_confidence(thin) == pytest.approx(0.5)
        wf = Workflow(name="thin", steps=[thin])
        pol = Policy(name="p", require_human_approval_below_confidence=0.8)
        report = evaluate_policy(wf, pol)
        assert not report.passed
        assert report.violations[0].rule == "require_human_approval_below_confidence"

    def test_structural_locator_counts_as_deterministic_target_evidence(self):
        step = Step(
            id="step_000",
            intent="click note field",
            action=ActionKind.CLICK,
            anchor=Anchor(
                template="t.png",
                structural=StructuralLocator(selector="#note-label"),
                region=(0, 0, 10, 10),
                click_point=(5, 5),
            ),
        )
        assert step_confidence(step) == pytest.approx(0.8)


# --- policy loading / example policies --------------------------------------


class TestPolicyLoading:
    def test_builtins_present(self):
        names = builtin_policy_names()
        assert "permissive" in names
        assert "clinical-write" in names
        assert "record-write" in names
        assert "screen-write" in names

    @pytest.mark.parametrize(
        "name", ["permissive", "clinical-write", "record-write", "screen-write"]
    )
    def test_example_policies_parse(self, name):
        pol = load_policy(name)
        assert isinstance(pol, Policy)
        assert pol.name == name

    def test_load_by_path(self, tmp_path):
        p = tmp_path / "custom.yaml"
        p.write_text("name: custom\nprohibit_unarmed_clicks: true\n")
        pol = load_policy(p)
        assert pol.name == "custom"
        assert pol.prohibit_unarmed_clicks is True

    def test_unknown_policy_raises(self):
        with pytest.raises(FileNotFoundError):
            load_policy("does-not-exist")

    def test_typo_rule_key_is_rejected(self, tmp_path):
        # extra="forbid": a mistyped rule must fail loudly, never silently no-op.
        p = tmp_path / "typo.yaml"
        p.write_text("name: typo\nprohibit_unarmed_click: true\n")  # missing 's'
        with pytest.raises(ValueError):
            load_policy(p)

    def test_clinical_write_fails_a_gappy_bundle(self):
        # Integration: the shipped strict policy refuses a gappy bundle.
        report = evaluate_policy(_gappy_workflow(), load_policy("clinical-write"))
        assert not report.passed

    def test_record_write_asks_for_exactly_what_clinical_write_asks(self):
        # The general write policy is for non-clinical systems of record. It
        # must never be a weaker gate, so its rules are pinned to clinical-write.
        def rules(policy: Policy) -> dict:
            return policy.model_dump(exclude={"name", "description"})

        record, clinical = load_policy("record-write"), load_policy("clinical-write")
        assert rules(record) == rules(clinical)
        assert policy_contract_sha256(record) != policy_contract_sha256(clinical)
        assert not re.search(r"clinic|patient|emr\b", record.description, re.I)

    def test_record_write_refuses_what_clinical_write_refuses(self):
        def refusals(name: str) -> list[tuple[str, str | None]]:
            report = evaluate_policy(_gappy_workflow(), load_policy(name))
            return [(v.rule, v.step_id) for v in report.violations]

        assert refusals("record-write")
        assert refusals("record-write") == refusals("clinical-write")

    def test_screen_write_is_record_write_without_the_idempotency_key_rule(self):
        # screen-write is for a customer without database or API access: a
        # write's declared check may read the screen after the save and the
        # reopened record. Such a check carries no system idempotency key, so
        # that one rule is dropped (the run's at-most-once ledger holds off a
        # repeated save). Every other rule is pinned to record-write.
        def rules(policy: Policy) -> dict:
            return policy.model_dump(
                exclude={"name", "description", "require_idempotency_key_for"}
            )

        screen, record = load_policy("screen-write"), load_policy("record-write")
        assert rules(screen) == rules(record)
        assert not screen.require_idempotency_key_for
        assert "write" in screen.require_system_effects_for
        assert not re.search(r"clinic|patient|emr\b", screen.description, re.I)

    def test_screen_write_refuses_a_save_with_no_check_and_passes_a_checked_one(
        self,
    ):
        unchecked = _clean_workflow()
        report = evaluate_policy(unchecked, load_policy("screen-write"))
        assert not report.passed
        assert any(
            v.rule == "require_system_effects_for" and v.step_id == "step_001"
            for v in report.violations
        )

        checked = _clean_workflow()
        checked.steps[1].effects = [
            Effect(
                kind=EffectKind.FIELD_EQUALS,
                value=ValueExpr(literal="Follow-up in two weeks"),
            )
        ]
        assert evaluate_policy(checked, load_policy("screen-write")).passed

    def test_screen_write_refuses_a_gappy_bundle(self):
        report = evaluate_policy(_gappy_workflow(), load_policy("screen-write"))
        assert not report.passed

    def test_an_app_selects_record_write_in_its_verify_yaml(self):
        from openadapt_flow.qualify.config import CampaignConfig

        campaign = CampaignConfig.model_validate({"policy": "record-write"})
        assert load_policy(campaign.policy).name == "record-write"

    def test_string_marker_cannot_suppress_inferred_write(self):
        step = _click(
            "continue",
            "Click Continue",
            ocr="Continue",
            risk="reversible",
        )
        step.risk_explanation = "operator-qualified override: reversible"
        step.risk_review_required = False

        report = evaluate_policy(
            Workflow(name="forged-override", steps=[step]),
            load_policy("clinical-write"),
        )

        assert any(
            violation.rule == "require_reviewed_action_risk"
            for violation in report.violations
        )

    def test_each_declared_actuation_path_needs_its_own_idempotency_key(self):
        step = _click(
            "step_000",
            "click 'Save'",
            ocr="Save",
            risk="irreversible",
        )
        step.effects = [
            Effect(
                kind=EffectKind.RECORD_WRITTEN,
                idempotency_key=ValueExpr(param="record_id"),
            )
        ]
        step.api_binding = ApiBinding(
            url_template="/api/records",
            effects=[Effect(kind=EffectKind.RECORD_WRITTEN)],
        )

        report = evaluate_policy(
            Workflow(name="alternative-paths", steps=[step]),
            load_policy("clinical-write"),
        )

        assert any(
            violation.rule == "require_idempotency_key_for"
            for violation in report.violations
        )

    def test_permissive_passes_clean_and_flags_unverified_write(self):
        assert evaluate_policy(_clean_workflow(), load_policy("permissive")).passed
        # An irreversible write with no postcondition trips the permissive floor.
        wf = Workflow(
            name="w",
            steps=[
                _click(
                    "step_000",
                    "click 'Save'",
                    ocr="Save",
                    risk="irreversible",
                    expect=[],
                )
            ],
        )
        assert not evaluate_policy(wf, load_policy("permissive")).passed


# -- untrusted policy names (console path) -----------------------------------


def test_load_builtin_policy_accepts_shipped_names_with_or_without_suffix():
    from openadapt_flow.policy import builtin_policy_names, load_builtin_policy

    name = builtin_policy_names()[0]
    assert load_builtin_policy(name) == load_builtin_policy(f"{name}.yaml")


@pytest.mark.parametrize(
    "name",
    ["../policy", "../../pyproject", "/etc/hosts", "policies/../policy", ""],
)
def test_load_builtin_policy_never_reaches_other_files(name, tmp_path):
    from openadapt_flow.policy import load_builtin_policy

    with pytest.raises(FileNotFoundError):
        load_builtin_policy(name)


def test_load_builtin_policy_ignores_a_same_named_file_in_cwd(tmp_path, monkeypatch):
    from openadapt_flow.policy import (
        builtin_policy_names,
        load_builtin_policy,
        load_policy,
    )

    name = builtin_policy_names()[0]
    (tmp_path / name).write_text("not: [valid")
    monkeypatch.chdir(tmp_path)
    # The operator CLI still prefers an explicit file path...
    with pytest.raises(ValueError):
        load_policy(name)
    # ...but the untrusted-name loader only ever reads the shipped policy.
    assert load_builtin_policy(name).name
