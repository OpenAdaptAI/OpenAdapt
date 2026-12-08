"""Native campaign contracts, including refusal when native evidence is incomplete."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from openadapt_flow.ir import StructuralLocator
from openadapt_flow.qualification_faults import verify_fault_mutation_receipt
from openadapt_flow.qualify import surfaces
from openadapt_flow.qualify.campaign import (
    apply_verify_config,
    check_ready,
    configure_project,
)
from openadapt_flow.qualify.windows import (
    WindowsEnvironmentObserver,
    WindowsFaultDriver,
)
from openadapt_flow.verification import VerificationTier
from tests.test_qualify_declarative import APP, _config, _context, _workflow


@pytest.fixture(autouse=True)
def _three_equal_frames_settle(monkeypatch):
    # These tests script exact capture sequences, so the driver signs after
    # three equal frames, as before the steady-frame wait. The tests below
    # that exercise the wait set their own clock and window.
    from openadapt_flow.qualify import windows

    monkeypatch.setattr(windows, "STEADY_FRAME_S", 0.0)
    monkeypatch.setattr(windows, "STEADY_INTERVAL_S", 0.0)


def native_config():
    return _config(
        app={
            **APP,
            "target": "windows",
            "surface": "remote_in_session",
            "session": "fixture:open",
            "reset": {"command": "true"},
        }
    )


def test_native_readiness_requires_native_locator_and_session():
    workflow = _workflow()
    config = native_config()
    save, _ = apply_verify_config(workflow, config)
    assert "automation_id" in " ".join(
        check_ready(workflow, config, save, dict(workflow.params))
    )
    save.anchor.structural = StructuralLocator(automation_id="commit", role="button")
    assert check_ready(workflow, config, save, dict(workflow.params)) == []
    config.app.session = None
    assert "app.session" in " ".join(
        check_ready(workflow, config, save, dict(workflow.params))
    )


class Native:
    def __init__(self):
        self.identity = ("fixture-runtime", "sha256:" + "a" * 64, "b" * 64, "c" * 64)

    def qualification_environment_identity(self):
        return self.identity


def test_native_environment_observes_machine_image_and_session_each_time():
    observed = WindowsEnvironmentObserver(application_version="fixture-1")
    backend = Native()
    first = observed.observe(backend, "windows")
    assert first.application_identity == "fixture-runtime"
    assert first.application_version == "fixture-1"
    assert first.session_identity_sha256 == "b" * 64
    # Session is re-observed but not baked into the transferable environment.
    backend.identity = (
        backend.identity[0],
        backend.identity[1],
        "d" * 64,
        backend.identity[3],
    )
    next_session = observed.observe(backend, "windows")
    assert next_session.environment_digest == first.environment_digest
    assert next_session.session_identity_sha256 != first.session_identity_sha256
    for index, replacement in [
        (0, "other-runtime"),
        (1, "sha256:" + "d" * 64),
        (3, "d" * 64),
    ]:
        value = list(Native().identity)
        value[index] = replacement
        backend.identity = tuple(value)
        assert (
            observed.observe(backend, "windows").environment_digest
            != first.environment_digest
        )
    backend.identity = Native().identity
    assert (
        WindowsEnvironmentObserver(application_version="fixture-2")
        .observe(backend, "windows")
        .environment_digest
        != first.environment_digest
    )


@pytest.mark.parametrize(
    "identity", [None, ("runtime",), ("runtime", "v", "bad", "bad")]
)
def test_native_observer_refuses_incomplete_environment(identity):
    backend = Native()
    backend.identity = identity
    with pytest.raises(ValueError):
        WindowsEnvironmentObserver(application_version="1").observe(backend, "windows")


def test_native_project_binds_observed_environment_and_distinct_fault_contract():
    workflow, config = _workflow(), native_config()
    save, _ = apply_verify_config(workflow, config)
    save.anchor.structural = StructuralLocator(automation_id="commit", role="button")
    native = Native()
    native.stage_qualification_fault = lambda *_: None
    native.agent_capabilities = lambda: {
        "qualification_faults_v1",
        "uia_v1",
        "context_environment_v1",
        "native_keyboard_lease_v1",
    }
    environment = surfaces.environment_payload(native, config)
    setup = configure_project(
        workflow,
        config,
        save=save,
        params=dict(workflow.params),
        environment=environment,
        campaign_id="native-campaign",
        minimum_effect_tier=VerificationTier.INDEPENDENT_SYSTEM,
    )
    bound = workflow.qualification.environment
    assert bound.target_kind == "windows"
    assert bound.application_identity == native.identity[0]
    assert (
        bound.environment_digest
        == setup.observer.observe(native, "windows").environment_digest
    )
    assert "headless_chromium" not in bound.required_capabilities
    assert isinstance(setup.driver, WindowsFaultDriver)
    assert surfaces.execution_fields(native, config) == {
        "execution_target_kind": "windows"
    }


def test_native_fault_receipt_signs_captured_mutation_and_cleans_owned_overlay():
    workflow = _workflow()
    workflow.steps[-1].anchor.structural = StructuralLocator(
        automation_id="commit", role="button"
    )
    workflow.steps[-1].anchor.identifier_region = (10, 10, 100, 30)
    driver = WindowsFaultDriver(workflow)
    staged, cleared = [], []
    backend = SimpleNamespace(
        stage_qualification_fault=lambda kind, locator, **kwargs: (
            staged.append((kind, locator)) or "owned-id"
        ),
        clear_qualification_fault=cleared.append,
        screenshot=lambda: b"changed frame",
    )
    context = _context("wrong_identity", backend=backend)
    mutation = driver.mutate(context)
    assert mutation is not None
    assert (
        mutation.receipt.after_input_sha256
        == hashlib.sha256(b"changed frame").hexdigest()
    )
    assert verify_fault_mutation_receipt(
        mutation.receipt, trusted_public_key_base64=driver.public_key_base64
    )
    assert staged[0][0] == "wrong_identity"
    driver.cleanup(backend)
    driver.cleanup(backend)
    assert cleared == ["owned-id"]


def test_native_staging_failure_never_becomes_a_fault_receipt():
    driver = WindowsFaultDriver(_workflow())
    assert driver.mutate(_context("ambiguity", SimpleNamespace())) is None
    assert driver.declined == "native_fault_staging_unavailable"


def test_native_environment_refuses_disabled_fault_agent_before_representative_run():
    native = Native()
    native.stage_qualification_fault = lambda *_: None
    native.agent_capabilities = lambda: {"uia_v1", "context_environment_v1"}
    with pytest.raises(ValueError, match="enabled fault"):
        surfaces.environment_payload(native, native_config())


@pytest.mark.parametrize(
    "recorded_click,identifier,expected",
    [
        ((300, 400), (100, 200, 160, 40), (-200, -200, 160, 40)),
        ((50, 60), (200, 210, 300, 30), (150, 150, 300, 30)),
        ((-40, 200), (-200, 10, 100, 20), (-160, -190, 100, 20)),
    ],
)
def test_native_wrong_identity_uses_the_recorded_identity_box_not_only_save_label(
    recorded_click, identifier, expected
):
    workflow = _workflow()
    anchor = workflow.steps[-1].anchor
    anchor.structural = StructuralLocator(automation_id="commit", role="button")
    anchor.click_point = recorded_click
    anchor.identifier_region = identifier
    staged = []

    def stage(kind, locator, *, identity_offset=None):
        staged.append((kind, locator, identity_offset))
        return "owned-id"

    backend = SimpleNamespace(
        stage_qualification_fault=stage, screenshot=lambda: b"changed frame"
    )
    driver = WindowsFaultDriver(workflow)
    assert driver._screen_fault(_context("wrong_identity", backend=backend)) is not None
    assert staged[0][0] == "wrong_identity"
    assert staged[0][2] == expected


def test_native_wrong_identity_without_recorded_region_refuses_mutation():
    workflow = _workflow()
    workflow.steps[-1].anchor.structural = StructuralLocator(
        automation_id="commit", role="button"
    )
    workflow.steps[-1].anchor.identifier_region = None
    staged = []
    backend = SimpleNamespace(
        stage_qualification_fault=lambda *args, **kwargs: staged.append(args)
    )
    driver = WindowsFaultDriver(workflow)
    assert driver._screen_fault(_context("wrong_identity", backend=backend)) is None
    assert driver.declined == "native_identity_region_unavailable" and staged == []


def test_native_environment_refuses_agent_without_real_keyboard_receipts():
    native = Native()
    native.stage_qualification_fault = lambda *_: None
    native.agent_capabilities = lambda: {
        "qualification_faults_v1",
        "uia_v1",
        "context_environment_v1",
    }
    with pytest.raises(ValueError, match="native keyboard lease"):
        surfaces.environment_payload(native, native_config())


class _FaultHost:
    """The replayer's screen-fault path, with the run's binding stubbed."""

    def __init__(self, driver, backend):
        from openadapt_flow.runtime.replay.qualification_faults import (
            QualificationFaultInjection,
        )

        self._mixin = QualificationFaultInjection
        self.backend = backend
        self.qualification_fault_driver = driver
        self.governed_authorization = SimpleNamespace(
            qualification_fault_driver_id=driver.driver_id,
            qualification_fault_driver_contract_sha256=driver.contract_sha256,
            qualification_fault_driver_key_id=driver.attestation_key_id,
        )
        self._qualification_fault_public_key = driver.public_key_base64
        self._qualification_fault_mutations = []

    context_kind = "ambiguity"
    detector_capture = None

    def _qualification_fault_context(self, **_kwargs):
        if self.context_kind == "stale_identity":
            context = _context("stale_identity", backend=self.backend)
            context.gate = "actuation_revalidation"
            context.capture_frame = self.detector_capture
            return context
        return _ambiguity(self.backend)

    def __getattr__(self, name):
        return getattr(self._mixin, name).__get__(self)

    def apply(self, before, capture=None):
        return self._mixin._apply_screen_fault_mutation(
            self,
            gate=(
                "actuation_revalidation"
                if self.context_kind == "stale_identity"
                else "target_resolution"
            ),
            step=SimpleNamespace(id="s3"),
            before_png=before,
            effect_verifier=None,
            capture=capture,
        )


def _ambiguity(backend=None):
    context = _context("ambiguity", backend=backend)
    context.gate = "target_resolution"
    return context


def _native_save_workflow():
    workflow = _workflow()
    workflow.steps[-1].anchor.structural = StructuralLocator(
        automation_id="commit", role="button"
    )
    workflow.steps[-1].anchor.identifier_region = (10, 10, 100, 30)
    return workflow


def _screens(frames, then):
    shots = list(frames)
    return lambda: shots.pop(0) if shots else then


def test_a_caret_blink_after_staging_still_binds_the_signed_frame(monkeypatch):
    # Hosted Windows, fault-ambiguity trial 3: the driver signed a settled
    # frame, then the caret in the note box toggled before the engine's own
    # capture, and identical staging read as a receipt for another frame.
    # The engine now captures until its frame is the one signed.
    from openadapt_flow.runtime.replay import qualification_faults as faults

    monkeypatch.setattr(faults, "SIGNED_FRAME_INTERVAL_S", 0.0)
    caret_on, caret_off = b"overlay, caret on", b"overlay, caret off"
    backend = SimpleNamespace(
        stage_qualification_fault=lambda kind, locator, **kw: "owned-id",
        clear_qualification_fault=lambda _id: None,
        # Driver settles on caret_on (three equal frames), the engine's
        # first two captures see caret_off, its third caret_on again.
        screenshot=_screens([caret_on] * 3 + [caret_off] * 2, caret_on),
    )
    host = _FaultHost(WindowsFaultDriver(_native_save_workflow()), backend)
    assert host.apply(b"before") == caret_on
    assert len(host._qualification_fault_mutations) == 1


def test_a_frame_the_driver_did_not_sign_is_never_staged(monkeypatch):
    from openadapt_flow.runtime.replay import qualification_faults as faults

    monkeypatch.setattr(faults, "SIGNED_FRAME_INTERVAL_S", 0.0)
    signed, other = b"overlay as signed", b"something else on screen"
    backend = SimpleNamespace(
        stage_qualification_fault=lambda kind, locator, **kw: "owned-id",
        clear_qualification_fault=lambda _id: None,
        screenshot=_screens([signed] * 3, other),
    )
    host = _FaultHost(WindowsFaultDriver(_native_save_workflow()), backend)
    with pytest.raises(RuntimeError) as raised:
        host.apply(b"before")
    # The refusal names the differing key, never a bound value.
    assert str(raised.value) == (
        "qualification_fault_receipt_binding_invalid: after_input_sha256"
    )
    assert hashlib.sha256(signed).hexdigest() not in str(raised.value)
    assert host._qualification_fault_mutations == []


def test_a_receipt_bound_to_another_run_names_only_the_differing_keys():
    from openadapt_flow.runtime.replay.qualification_faults import (
        QualificationFaultInjection,
    )

    driver = WindowsFaultDriver(_native_save_workflow())
    frame = b"overlay"
    backend = SimpleNamespace(
        stage_qualification_fault=lambda kind, locator, **kw: "owned-id",
        clear_qualification_fault=lambda _id: None,
        screenshot=lambda: frame,
    )
    receipt = driver.mutate(_ambiguity(backend)).receipt
    host = _FaultHost(driver, backend)
    context = SimpleNamespace(
        **{
            **vars(_ambiguity()),
            "run_id_sha256": "b" * 64,
            "gate": "identity_verification",
        }
    )
    with pytest.raises(RuntimeError) as raised:
        QualificationFaultInjection._validate_fault_mutation(
            host,
            context,
            receipt,
            after_input_sha256=hashlib.sha256(frame).hexdigest(),
        )
    assert str(raised.value) == (
        "qualification_fault_receipt_binding_invalid: gate,run_id_sha256"
    )
    assert host._qualification_fault_mutations == []


def _refusing_lease():
    from openadapt_flow.backend import StructuralResolutionRefused

    def capture():
        raise StructuralResolutionRefused(
            "native keyboard lease observation unavailable"
        )

    return capture


@pytest.mark.parametrize("plain_matches", [True, False], ids=["match", "differs"])
def test_a_stale_surface_that_refuses_the_lease_keeps_the_halt(
    monkeypatch, plain_matches
):
    # Hosted Windows, fault-stale-identity: the staged overlay covers the
    # focused note box, so the consequential click's revalidation capture
    # (a native keyboard lease) refuses. That refusal is the halt. The driver
    # then signs the plain screenshot. The receipt is recorded only when the
    # engine's own plain capture has exactly that digest; the refusal stands
    # either way, unchanged.
    from openadapt_flow.backend import StructuralResolutionRefused
    from openadapt_flow.runtime.replay import qualification_faults as faults

    monkeypatch.setattr(faults, "SIGNED_FRAME_INTERVAL_S", 0.0)
    signed, other = b"stale surface as signed", b"a different frame"
    backend = SimpleNamespace(
        stage_qualification_fault=lambda kind, locator, **kw: "owned-id",
        clear_qualification_fault=lambda _id: None,
        # The driver settles on ``signed``; the engine then sees ``signed``
        # again or only ``other``.
        screenshot=_screens([signed] * 3, signed if plain_matches else other),
    )
    host = _FaultHost(WindowsFaultDriver(_native_save_workflow()), backend)
    host.context_kind = "stale_identity"
    host.detector_capture = lease = _refusing_lease()
    with pytest.raises(StructuralResolutionRefused) as raised:
        host.apply(b"before", capture=lease)
    assert str(raised.value) == "native keyboard lease observation unavailable"
    recorded = host._qualification_fault_mutations
    if plain_matches:
        assert len(recorded) == 1
        assert recorded[0].after_input_sha256 == hashlib.sha256(signed).hexdigest()
        assert recorded[0].fault_kind == "stale_identity"
    else:
        assert recorded == []


def test_a_rejected_stale_surface_case_has_no_receipt_to_certify(monkeypatch):
    # The campaign certifies a fault case only from the run report's exact
    # signed receipt; with the digests apart the report has none, so the
    # case evidence is refused ("requires exactly one fault_receipt").
    from openadapt_flow.backend import StructuralResolutionRefused
    from openadapt_flow.runtime.replay import qualification_faults as faults

    monkeypatch.setattr(faults, "SIGNED_FRAME_INTERVAL_S", 0.0)
    backend = SimpleNamespace(
        stage_qualification_fault=lambda kind, locator, **kw: "owned-id",
        clear_qualification_fault=lambda _id: None,
        screenshot=_screens([b"signed"] * 3, b"moved on"),
    )
    host = _FaultHost(WindowsFaultDriver(_native_save_workflow()), backend)
    host.context_kind = "stale_identity"
    host.detector_capture = lease = _refusing_lease()
    with pytest.raises(StructuralResolutionRefused):
        host.apply(b"before", capture=lease)
    assert host._qualification_fault_mutations == []


def test_a_plain_capture_refusal_is_never_rebound(monkeypatch):
    # Without a separate detector capture there is nothing to fall back to:
    # a refusal from the plain screenshot itself records nothing.
    from openadapt_flow.backend import StructuralResolutionRefused
    from openadapt_flow.runtime.replay import qualification_faults as faults

    monkeypatch.setattr(faults, "SIGNED_FRAME_INTERVAL_S", 0.0)
    shots = [b"signed"] * 3

    def screenshot():
        if shots:
            return shots.pop(0)
        raise StructuralResolutionRefused("plain capture refused")

    backend = SimpleNamespace(
        stage_qualification_fault=lambda kind, locator, **kw: "owned-id",
        clear_qualification_fault=lambda _id: None,
        screenshot=screenshot,
    )
    host = _FaultHost(WindowsFaultDriver(_native_save_workflow()), backend)
    with pytest.raises(StructuralResolutionRefused):
        host.apply(b"before")
    assert host._qualification_fault_mutations == []


class _Clock:
    """A monotonic clock that moves only when the code under test sleeps."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _blinking_caret(clock, *, stops_at=None, half_period_s=0.53):
    """Caret hidden first, toggling each half period; shown once it stops."""
    caret_on, caret_off = b"overlay, caret on", b"overlay, caret off"

    def capture():
        if stops_at is not None and clock.now >= stops_at:
            return caret_on
        return caret_on if int(clock.now / half_period_s) % 2 else caret_off

    return capture, caret_on, caret_off


def _steady_clock(monkeypatch):
    from openadapt_flow.qualify import windows

    clock = _Clock()
    monkeypatch.setattr(windows, "time", clock)
    monkeypatch.setattr(windows, "STEADY_FRAME_S", 1.2)
    monkeypatch.setattr(windows, "STEADY_INTERVAL_S", 0.1)
    monkeypatch.setattr(windows, "STEADY_BUDGET_S", 8.0)
    return clock


def test_a_frame_caught_mid_blink_is_never_signed(monkeypatch):
    # Hosted Windows, fault-ambiguity: the driver signed three equal frames
    # in the caret's last hidden phase, Windows then stopped the blink with
    # the caret shown, and the engine never saw the signed bytes again
    # (receipt_binding_invalid: after_input_sha256, a FAILED trial).
    from openadapt_flow.qualify.windows import _steady_screenshot

    clock = _steady_clock(monkeypatch)
    capture, caret_on, _ = _blinking_caret(clock, stops_at=3.0)
    assert _steady_screenshot(capture) == caret_on
    # Signed only once the blink stopped, not in any earlier phase.
    assert clock.now > 3.0


def test_the_steady_frame_binds_after_the_blink_stops(monkeypatch):
    from openadapt_flow.runtime.replay import qualification_faults as faults

    monkeypatch.setattr(faults, "SIGNED_FRAME_INTERVAL_S", 0.0)
    clock = _steady_clock(monkeypatch)
    capture, caret_on, _ = _blinking_caret(clock, stops_at=3.0)
    backend = SimpleNamespace(
        stage_qualification_fault=lambda kind, locator, **kw: "owned-id",
        clear_qualification_fault=lambda _id: None,
        screenshot=capture,
    )
    host = _FaultHost(WindowsFaultDriver(_native_save_workflow()), backend)
    assert host.apply(b"before") == caret_on
    assert len(host._qualification_fault_mutations) == 1


def test_a_caret_that_never_stops_falls_back_to_three_equal_frames(monkeypatch):
    # A caret set to blink forever never holds still for a whole cycle; the
    # driver still signs a settled frame, which the engine sees again within
    # a blink.
    from openadapt_flow.qualify.windows import _steady_screenshot

    clock = _steady_clock(monkeypatch)
    capture, caret_on, caret_off = _blinking_caret(clock)
    assert _steady_screenshot(capture) in {caret_on, caret_off}
    assert clock.now >= 8.0


def test_an_unavailable_capture_signs_nothing(monkeypatch):
    from openadapt_flow.qualify.windows import _steady_screenshot

    _steady_clock(monkeypatch)

    def capture():
        raise OSError("no desktop")

    assert _steady_screenshot(capture) is None
