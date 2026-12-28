"""Tests for opt-in background observation in Shadow Mode."""

from __future__ import annotations

from typing import Any

from openadapt_desktop.shadow_background import (
    BackgroundObservationConfig,
    BackgroundObservationWorker,
)


def test_background_worker_filters_excluded_apps_and_target_window() -> None:
    observed: list[dict[str, Any]] = []
    worker = BackgroundObservationWorker(
        observed.append,
        config=BackgroundObservationConfig(
            enabled=True,
            target_window_owner="WindowsApp",
            excluded_apps=("1Password", "Bitwarden"),
            pause_on_call=True,
            poll_interval_s=5.0,
        ),
        active_window_fn=lambda: ("", ""),
        call_active_fn=lambda: False,
        use_os_hooks=False,
    )
    worker.start()
    try:
        # Excluded password manager is ignored.
        assert worker.record_interaction("click", owner="1Password", title="Vault") is False
        # Non-matching app is ignored when scoped to WindowsApp.
        assert worker.record_interaction("click", owner="Chrome", title="Docs") is False
        # Target VDI host window is observed.
        assert (
            worker.record_interaction(
                "click", owner="WindowsApp", title="Client A - Win365", x=100, y=200
            )
            is True
        )
        assert worker.events_observed == 1
        assert observed[0]["app"] == "WindowsApp"
        assert observed[0]["type"] == "click"
    finally:
        worker.stop()


def test_background_worker_auto_pauses_during_active_call() -> None:
    observed: list[dict[str, Any]] = []
    in_call = {"active": True}
    worker = BackgroundObservationWorker(
        observed.append,
        config=BackgroundObservationConfig(
            enabled=True,
            target_window_owner=None,
            pause_on_call=True,
            poll_interval_s=5.0,
        ),
        active_window_fn=lambda: ("WindowsApp", "Client A"),
        call_active_fn=lambda: in_call["active"],
        use_os_hooks=False,
    )
    worker.start()
    try:
        assert worker.record_interaction("click", owner="WindowsApp", title="Client A") is False
        assert worker.paused_for_call is True
        assert worker.events_observed == 0

        in_call["active"] = False
        assert worker.record_interaction("click", owner="WindowsApp", title="Client A") is True
        assert worker.paused_for_call is False
        assert worker.events_observed >= 1
        assert any(e["type"] == "click" and e["app"] == "WindowsApp" for e in observed)
    finally:
        worker.stop()
        assert worker.running is False


def test_background_worker_feeds_real_shadow_observer_without_window_titles(tmp_path: Any) -> None:
    """End-to-end test: BackgroundObservationWorker emits ShadowEvent into real ShadowObserver."""
    import time

    import pytest

    shadow = pytest.importorskip("openadapt_capture.shadow")
    from openadapt_desktop.shadow_mode import ShadowModeService

    n = shadow.notice()
    obs = shadow.ShadowObserver(
        shadow.ShadowConfig(enabled=True, store_path=None),
        acknowledgement=shadow.Acknowledgement(n["version"], n["sha256"], time.time()),
        digest_key=bytes(32),
    )
    service = ShadowModeService(tmp_path, shadow_dir=tmp_path / "shadow", autostart_scanner=False)
    service._observer = obs
    worker = BackgroundObservationWorker(
        service._on_background_event,
        config=BackgroundObservationConfig(enabled=True, poll_interval_s=5.0),
        active_window_fn=lambda: ("", ""),
        call_active_fn=lambda: False,
        use_os_hooks=False,
    )
    worker.start()
    try:
        assert worker.record_interaction("click", owner="WindowsApp", title="Secret Title") is True
        assert (
            worker.record_interaction("key_category", owner="WindowsApp", key_category="enter")
            is True
        )
        symbols = obs.symbols()
        assert len(symbols) >= 2
    finally:
        worker.stop()
        obs.shutdown()
