"""Dispatcher methods kept out of :mod:`openadapt_desktop.dispatch` for size.

:class:`EngineDispatcher` inherits :class:`DispatchExtensions` and registers its
commands. The methods here cover shadow mode and Discovery under the
organization's policy, what a run on this computer can do, the stop queue's
cards, and stopping or resuming a run. ``EngineDispatcher.__init__`` sets the
state they read.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from loguru import logger

if TYPE_CHECKING:
    from openadapt_desktop.config import EngineConfig


class DispatchExtensions:
    """Methods of :class:`EngineDispatcher`; never used on its own."""

    config: EngineConfig
    services: Any
    emit: Callable[[str, dict], None]
    _approval_watches: dict[str, dict[str, Any]]
    _running_items: set[str]
    _shadow_lock: threading.RLock
    _shadow: Any
    _shadow_resumed: bool
    _discovery: Any
    _runtime_inventory: Any
    # Defined on EngineDispatcher.
    get_item_approval: Callable[..., dict]
    _approval_switches: Callable[..., list[dict]]
    _rearm_offer: Callable[[str], dict | None]

    @property
    def shadow(self) -> Any:
        with self._shadow_lock:
            if self._shadow is None:
                from openadapt_desktop.shadow_mode import ShadowModeService

                self._shadow = ShadowModeService(
                    self.config.data_dir,
                    emit=lambda *a: self.emit(*a),
                    discovery=self.discovery,
                )
            if not self._shadow_resumed:
                self._shadow_resumed = True
                self._shadow.resume()
            return self._shadow

    @property
    def discovery(self) -> Any:
        """The one Discovery service, bound to this computer's Cloud host."""
        with self._shadow_lock:
            if self._discovery is None:
                from openadapt_desktop.policy import fetch_effective_policy
                from openadapt_desktop.semantic_discovery import shared_discovery_service

                # Kept only once it knows its Cloud host, so no other thread
                # can use it before the organization's policy applies.
                service = shared_discovery_service(self.config.data_dir)
                service.connect_cloud(lambda: self.config.hosted_host, fetch_effective_policy)
                self._discovery = service
            return self._discovery

    def _org_policy_changed(self) -> None:
        """A new organization policy applies at once, also to a running worker."""
        if self._discovery is None:
            return
        self._discovery.reload_org_policy()
        if self._shadow is not None:
            try:
                self._shadow.reconcile_background()
            except (OSError, ValueError) as exc:
                logger.warning("Background observation not updated: {}", type(exc).__name__)

    def _shadow_live_tap(self) -> Any:
        if self._shadow is None:
            return None
        return self._shadow.live_tap()

    def _bound_recording_target(self, target: Any) -> Any:
        """The target with exactly one remote window named, or ``ValueError``."""

        def list_windows(preset: str) -> list[dict[str, Any]]:
            from openadapt_desktop.flow_features import FlowFeatureUnavailable, flow_feature

            try:
                presets = flow_feature("backends.remote_window_presets")
            except FlowFeatureUnavailable:
                reason = self.runtime_inventory.capabilities()["remote_window_presets"].reason
                raise ValueError(f"{reason} Nothing was recorded.") from None
            try:
                return list(presets.list_host_windows(preset=preset))
            except (RuntimeError, OSError):
                raise ValueError(
                    "Desktop couldn't look for open remote desktop windows. Enter the "
                    "window's owner and title instead. Nothing was recorded."
                ) from None

        return target.bound_for_recording(list_windows)

    @property
    def runtime_inventory(self) -> Any:
        """What a run on this computer can really do."""

        if self._runtime_inventory is None:
            from openadapt_desktop.runtime_capabilities import for_engine

            self._runtime_inventory = for_engine(
                self.services.flow_bridge, Path(self.config.data_dir)
            )
        return self._runtime_inventory

    def get_runtime_capabilities(self, **_params: Any) -> dict:
        """What works here and, for what doesn't, why, in plain words."""

        return self.runtime_inventory.report()

    def _stop_cards(self) -> list[dict]:
        """Every card the queue shows now, rebuilt from the stores."""

        from openadapt_desktop import exception_queue, stop_queue
        from openadapt_desktop.outcomes import INTERRUPTED
        from openadapt_desktop.work_items import OPEN, TEACHING, public_item

        names = {
            row.get("bundle_id"): row.get("workflow_name") or row.get("capture_id") or ""
            for row in self.services.db.list_bundles(limit=500)
        }
        cards: list[dict] = []
        for row in self.services.db.list_work_items(statuses=(OPEN, TEACHING)):
            item = public_item(row, include_values=True)
            item["source"] = "item"
            item["task_name"] = names.get(row["workflow_id"]) or row["workflow_id"]
            if item["halt_kind"] in INTERRUPTED and item["nothing_written"]:
                card = stop_queue.card_for_resume(
                    {
                        "paused": True,
                        "pause_reason": item["halt_kind"],
                        "item": item,
                        "resume_unavailable": self.runtime_inventory.checkpoint_resume().reason,
                    }
                )
            else:
                card = stop_queue.card_for_item(item)
            if card is not None:
                cards.append(card)
        for workflow_id in sorted(
            {str(w.get("workflow_id") or "") for w in list(self._approval_watches.values())}
        ):
            state = self.get_item_approval(workflow_id=workflow_id)
            if state.get("ok") and state.get("waiting"):
                state["task_name"] = names.get(workflow_id) or workflow_id
                card = stop_queue.card_for_approval(state)
                if card is not None:
                    cards.append(card)
        for switch in self._approval_switches(names):
            switch["rearm"] = self._rearm_offer(switch["workflow_id"])
            card = stop_queue.card_for_rearm(switch)
            if card is not None:
                cards.append(card)
        return stop_queue.sort_cards(cards + exception_queue.stop_cards())

    def stop_item(self, **params: Any) -> dict:
        """Stop the run in progress now. Served while it runs.

        A stopped run leaves no result, so its item comes back as "check the
        record": the save may already have gone through.
        """

        item_id = str(params.get("item_id") or "")
        if item_id and item_id not in self._running_items:
            return {"ok": False, "code": "not_running", "error": "That item isn't running."}
        stop = getattr(self.services.flow_bridge, "stop_active", None)
        if stop is None or not stop():
            starting = bool(self._running_items)
            return {
                "ok": False,
                "code": "starting" if starting else "not_running",
                "error": (
                    "The item is starting or finishing. Try again in a moment."
                    if starting
                    else "Nothing is running."
                ),
            }
        self.services.audit.log("item_stopped", item_id=item_id)
        return {"ok": True}

    def resume_from_checkpoint(self, **params: Any) -> dict:
        """Continue an interrupted run from its last checkpoint, if that can work.

        Checks the person's authorization and that the stop is still the one
        they saw. Then it refuses, with the reason: no Flow can continue such
        a run (:meth:`RuntimeCapabilityInventory.checkpoint_resume`). It never
        starts the item again and calls that a resume.
        """

        def refused(code: str, error: str) -> dict:
            return {"ok": False, "resumed": False, "code": code, "error": error}

        if params.get("authorized") is not True:
            return refused("not_authorized", "Say that you want this run to continue first.")
        card_id = str(params.get("card_id") or "")
        card = next((c for c in self._stop_cards() if c["card_id"] == card_id), None)
        if card is None:
            return refused(
                "card_changed",
                "This stop changed or was answered since you saw it. Nothing changed; "
                "look at it again.",
            )
        if card["kind"] != "resume_checkpoint":
            return refused("not_paused", "This stop isn't an interrupted run. Nothing changed.")
        if (
            card["evidence"].get("flagged_instructions")
            and params.get("acknowledged_flagged_text") is not True
        ):
            return refused(
                "flagged_text",
                "Text on the screen read like instructions to an agent. Read it and confirm "
                "that first. Nothing changed.",
            )
        return refused(
            "resume_unavailable",
            f"{self.runtime_inventory.checkpoint_resume().reason} Nothing changed.",
        )
