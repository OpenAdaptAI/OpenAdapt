"""Shadow mode in Desktop: the opt-in notice, the status, and the prompt.

Shadow mode is OpenAdapt Capture's shadow miner
(``openadapt_capture.shadow``): it notices a task a person repeats across
apps and offers "You did this N times today." with **Review draft** and
**Ignore**. This module is Desktop's side of it.

* **Off by default, on only by the person.** The only way to turn it on is
  :meth:`ShadowModeService.enable`, called from Desktop's own window with the
  hash of the notice the person was shown. Nothing in ``EngineConfig``, the
  environment, the hosted policy, the tray's loopback socket, or the phone
  portal can turn it on. There is no admin or remote mode.
* **The notice is Capture's.** :meth:`notice` returns it as Capture defines
  it, and :meth:`enable` records the acknowledgement time locally through
  Capture's consent ledger.
* **Off erases it.** :meth:`turn_off` erases the buffer, its key, and any
  saved drafts. :meth:`purge_and_disable` also erases the ignore list and
  records the revocation time. :meth:`pause` stops recording until
  :meth:`unpause`, and stays paused across a restart.
* **One lifecycle with Discovery.** Background observation feeds both this
  miner and :mod:`openadapt_desktop.semantic_discovery`. One worker runs while
  shadow mode is on and not paused, and either background observation or a
  Discovery level is on. :meth:`reconcile_background` starts or stops it after
  every change, including a resume and an engine start. :meth:`purge` erases
  what both kept.
* **Cleared on exit.** :meth:`close` (a clean engine exit, or ``atexit``)
  erases the buffer and its key. A buffer left by a crash is erased at the
  next start, before a new one begins.
* **Unsynced app data.** Everything lives in the platform's app-data folder
  (``~/Library/Application Support/ai.openadapt.desktop/shadow`` on macOS,
  ``%LOCALAPPDATA%\\ai.openadapt.desktop\\shadow`` on Windows), not under
  ``data_dir``, which a person may point at a synced folder. Shadow mode
  refuses to start if that folder resolves inside a known sync root.
  OpenAdapt never sends shadow mode data off this computer, and nothing here
  opens a network connection. OS backup, sync, or endpoint security tools
  can still copy local files; the notice says so.

Events reach the miner through the recorder's live tap while Desktop records
(see :meth:`live_tap`). The miner is scanned every ``scan_interval_s``
seconds while shadow mode is on.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from openadapt_desktop.private_fs import ensure_private_dir, make_private_file
from openadapt_desktop.semantic_discovery import (
    SemanticDiscoveryService,
    shared_discovery_service,
)
from openadapt_desktop.shadow_background import (
    DEFAULT_EXCLUDED_APPS,
    BackgroundObservationConfig,
    BackgroundObservationWorker,
)

EmitFn = Callable[[str, dict], None]

STATE_EVENT = "shadow_state"
PROMPT_EVENT = "shadow_prompt"
BUFFER_HOURS = 24
APP_ID = "ai.openadapt.desktop"
_BUFFER_FILES = ("buffer.db", "buffer.db-journal", "buffer.db-wal", "buffer.db-shm")


def default_shadow_dir() -> Path:
    """Desktop's shadow folder in the platform's local, unsynced app data."""

    try:
        from openadapt_capture.shadow.storage import app_data_dir
    except Exception:  # an older Capture; same rule, computed here
        home = Path.home()
        if sys.platform == "darwin":
            base = home / "Library" / "Application Support"
        elif sys.platform == "win32":
            base = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
        else:
            base = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
        return base / APP_ID / "shadow"
    return app_data_dir(APP_ID) / "shadow"


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` to a file that is owner-only from the moment it exists."""

    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    make_private_file(tmp)
    os.replace(tmp, path)


def _close_at_exit(ref: weakref.ref) -> None:
    service = ref()
    if service is not None:
        service.close()


def _ignore_event(payload: dict[str, Any]) -> None:
    """Shadow mode's side when only Discovery is on."""


class ShadowModeUnavailable(RuntimeError):
    """The installed OpenAdapt Capture has no shadow mode."""


def _capture_shadow() -> Any:
    try:
        from openadapt_capture import shadow
        from openadapt_capture.shadow import consent  # noqa: F401
    except Exception as exc:  # ImportError, or a broken optional dependency
        raise ShadowModeUnavailable(
            "this OpenAdapt Capture has no shadow mode; update OpenAdapt Desktop"
        ) from exc
    if not hasattr(shadow, "ConsentLedger"):
        raise ShadowModeUnavailable("this OpenAdapt Capture's shadow mode has no notice")
    return shadow


class _CurrentObserver:
    """What a recording's live tap feeds: whichever observer is current.

    A tap lives for one recording, but the observer can be replaced while it
    runs (a work-site change) or shut (Delete everything and turn off). Each
    event goes to the observer that is current when it arrives, or nowhere.
    """

    def __init__(self, service: ShadowModeService) -> None:
        self._service = service

    def observe(self, event: Any) -> None:
        with self._service._lock:
            observer = self._service._observer
            if observer is not None and observer.enabled:
                observer.observe(event)


class _Notifier:
    def __init__(self, service: ShadowModeService) -> None:
        self._service = service

    def offer(self, prompt: Any) -> None:
        self._service._offer(prompt.payload())


class ShadowModeService:
    """Desktop's owner of one person's shadow mode."""

    def __init__(
        self,
        data_dir: Path,
        emit: EmitFn | None = None,
        *,
        shadow_dir: Path | None = None,
        key_store: Any = None,
        clock: Callable[[], float] = time.time,
        scan_interval_s: float = 60.0,
        autostart_scanner: bool = True,
        discovery: SemanticDiscoveryService | None = None,
        worker_factory: Callable[..., Any] = BackgroundObservationWorker,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.dir = Path(shadow_dir) if shadow_dir is not None else default_shadow_dir()
        # Earlier builds of this branch kept shadow files under data_dir.
        self._legacy_dir = self.data_dir / "shadow"
        self._emit = emit or (lambda event, data: None)
        self._key_store = key_store
        self._clock = clock
        self._scan_interval_s = float(scan_interval_s)
        self._autostart = autostart_scanner
        self._lock = threading.RLock()
        self._observer: Any = None
        self._pending: dict[str, dict[str, Any]] = {}
        self._stop = threading.Event()
        self._scanner: threading.Thread | None = None
        self._atexit_registered = False
        self.discovery = discovery or shared_discovery_service(self.data_dir)
        # A policy that arrives late can allow or stop observation.
        self.discovery.on_org_policy_refreshed = self.reconcile_background
        self._worker_factory = worker_factory
        self._use_os_hooks = True
        self._bg_worker: Any = None
        #: The settings the running worker was started with.
        self._bg_running: tuple[BackgroundObservationConfig, bool] | None = None

    # ------------------------------------------------------------- paths

    def _check_location(self) -> None:
        """Refuse to keep anything in a folder a sync client may copy."""

        try:
            from openadapt_capture.shadow.storage import require_unsynced
        except Exception:
            return  # an older Capture has no shadow mode to start anyway
        require_unsynced(self.dir)

    @property
    def _state_path(self) -> Path:
        return self.dir / "state.json"

    @property
    def _domains_path(self) -> Path:
        return self.dir / "work_domains.json"

    @property
    def _background_path(self) -> Path:
        return self.dir / "background.json"

    @property
    def _drafts_dir(self) -> Path:
        return self.dir / "drafts"

    def _ledger(self) -> Any:
        return _capture_shadow().ConsentLedger(self.dir / "consent.json")

    def _write_json(self, path: Path, data: Any) -> None:
        ensure_private_dir(path.parent, root=self.dir)
        _write_private(path, json.dumps(data, indent=2, sort_keys=True))

    def _read_json(self, path: Path, default: Any) -> Any:
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return default

    # ------------------------------------------------------------- queries

    def available(self) -> bool:
        try:
            _capture_shadow()
        except ShadowModeUnavailable:
            return False
        return True

    def work_domains(self) -> list[str]:
        domains = self._read_json(self._domains_path, [])
        return sorted(d for d in domains if isinstance(d, str)) if isinstance(domains, list) else []

    def _load_background_config(self) -> BackgroundObservationConfig:
        raw = self._read_json(self._background_path, {})
        if not isinstance(raw, dict):
            return BackgroundObservationConfig()
        raw_excluded = raw.get("excluded_apps")
        excluded = (
            tuple(str(x).strip() for x in raw_excluded if str(x).strip())
            if isinstance(raw_excluded, list)
            else DEFAULT_EXCLUDED_APPS
        )
        target = raw.get("target_window_owner")
        target_str = str(target).strip() if isinstance(target, str) and target.strip() else None
        return BackgroundObservationConfig(
            enabled=bool(raw.get("enabled", False)),
            target_window_owner=target_str,
            excluded_apps=excluded,
            pause_on_call=bool(raw.get("pause_on_call", True)),
        )

    def _on_background_event(self, payload: dict[str, Any]) -> None:
        # Stopping the worker waits for its thread while holding the lock, so
        # this drops an event that arrives then instead of waiting for it.
        if not self._lock.acquire(timeout=0.5):
            return
        try:
            observer = self._observer
            if observer is None or not observer.enabled or observer.paused:
                return
            try:
                from openadapt_capture.shadow.events import ShadowEvent
            except ImportError:
                return
            raw_kind = str(payload.get("type") or "")
            kind_map = {
                "window_focus": "focus",
                "click": "click",
                "key_category": "key",
            }
            shadow_kind = kind_map.get(raw_kind)
            if shadow_kind is None:
                return
            app_name = str(payload.get("app") or "").strip() or None
            key_name = (
                str(payload.get("key_category")).strip() if payload.get("key_category") else None
            )
            event = ShadowEvent(
                timestamp=float(payload.get("timestamp") or self._clock()),
                kind=shadow_kind,  # type: ignore[arg-type]
                app=app_name,
                key=key_name if shadow_kind == "key" else None,
            )
            try:
                observer.observe(event)
            except (TypeError, ValueError):
                pass
        finally:
            self._lock.release()

    def _stop_background_worker(self) -> None:
        worker, self._bg_worker = self._bg_worker, None
        self._bg_running = None
        if worker is not None:
            worker.stop()

    def _background_wanted(self) -> tuple[BackgroundObservationConfig, bool] | None:
        """``(settings, whether Shadow mode listens too)``, or None to stay off."""
        if self._observer is None or not self._observer.enabled or self._observer.paused:
            return None
        if not self.discovery.background_allowed():
            return None
        config = self._load_background_config()
        discovering = self.discovery.effective_policy()["tier"] != "L0_off"
        if not (config.enabled or discovering):
            return None
        return config, config.enabled

    def reconcile_background(self) -> bool:
        """Make the worker match the settings. Returns whether it runs."""
        with self._lock:
            wanted = self._background_wanted()
            running = self._bg_worker is not None and self._bg_worker.running
            if wanted is not None and running and wanted == self._bg_running:
                return True
            self._stop_background_worker()
            if wanted is None:
                return False
            config, for_shadow = wanted
            self._bg_worker = self._worker_factory(
                self._on_background_event if for_shadow else _ignore_event,
                config=config,
                data_dir=self.data_dir,
                clock=self._clock,
                use_os_hooks=self._use_os_hooks,
                semantic_discovery=self.discovery,
            )
            self._bg_running = wanted
            self._bg_worker.start()
            return True

    def discovery_state(self) -> dict[str, Any]:
        """Whether Discovery observes now and, if not, the one thing missing."""
        with self._lock:
            level = self.discovery.effective_policy()["tier"]
            active = self._observer is not None and self._observer.enabled
            waiting: str | None = None
            if not self.discovery.background_allowed():
                waiting = "org_policy"
            elif level == "L0_off":
                waiting = "discovery_off"
            elif not active:
                waiting = "shadow_mode_off"
            elif self._observer.paused:
                waiting = "paused"
            running = self._bg_worker is not None and self._bg_worker.running
            return {
                "level": level,
                "observing": bool(running and waiting is None),
                "waiting_for": waiting,
            }

    def set_background(
        self,
        enabled: bool,
        *,
        target_window_owner: str | None = None,
        excluded_apps: list[str] | None = None,
        pause_on_call: bool = True,
        use_os_hooks: bool = True,
    ) -> dict[str, Any]:
        """Start or stop opt-in standalone background observation."""
        with self._lock:
            if self._observer is None or not self._observer.enabled:
                raise PermissionError(
                    "shadow mode must be turned on before enabling background observation"
                )
            target_clean = (
                target_window_owner.strip()
                if isinstance(target_window_owner, str) and target_window_owner.strip()
                else None
            )
            if enabled and not self.discovery.background_allowed():
                raise PermissionError(
                    "your organization's policy doesn't allow background observation"
                )
            excluded = (
                [str(x).strip() for x in excluded_apps if str(x).strip()]
                if excluded_apps is not None
                else list(self._load_background_config().excluded_apps)
            )
            self._write_json(
                self._background_path,
                {
                    "enabled": bool(enabled),
                    "target_window_owner": target_clean,
                    "excluded_apps": excluded,
                    "pause_on_call": bool(pause_on_call),
                },
            )
            self._use_os_hooks = use_os_hooks
            self.reconcile_background()
        self._emit_state()
        return self.status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            active = self._observer is not None and self._observer.enabled
            ack = None
            if self.available():
                current = self._ledger().current()
                ack = current.acknowledged_at if current is not None else None
            bg_running = bool(active and self._bg_worker is not None and self._bg_worker.running)
            bg_cfg = self._load_background_config()
            watches: str | None = None
            if bg_running:
                watches = "background"
            elif active:
                watches = "recordings"
            return {
                "available": self.available(),
                "active": active,
                "paused": bool(active and self._observer.paused),
                "location": str(self.dir),
                "acknowledged_at": ack,
                "buffer_hours": BUFFER_HOURS,
                "work_domains": self.work_domains(),
                "keys_in_keychain": bool(active and self._observer.keys_persisted),
                "epoch_ends_at": self._observer.epoch_ends_at if active else None,
                "watches": watches,
                "background_active": bg_running,
                "background_enabled": bg_cfg.enabled,
                "discovery": self.discovery_state(),
                "background_target_window": bg_cfg.target_window_owner,
                "background_pause_on_call": bg_cfg.pause_on_call,
                "background_excluded_apps": list(bg_cfg.excluded_apps),
                "background_paused_for_call": bool(
                    self._bg_worker is not None and self._bg_worker.paused_for_call
                ),
                "background_events_observed": (
                    self._bg_worker.events_observed if self._bg_worker is not None else 0
                ),
                "pending": list(self._pending.values()),
            }

    def notice(self) -> dict[str, Any]:
        return _capture_shadow().notice()

    # ------------------------------------------------------------- on / off

    def enable(self, notice_sha256: str, acknowledged: bool) -> dict[str, Any]:
        """Turn shadow mode on after the person acknowledged the notice.

        ``notice_sha256`` must be the hash of the notice the window showed;
        ``acknowledged`` must be True (the person clicked the button).
        """

        shadow = _capture_shadow()
        if acknowledged is not True:
            raise PermissionError("shadow mode turns on only after the notice is acknowledged")
        with self._lock:
            self._check_location()
            ensure_private_dir(self.dir)
            ack = self._ledger().acknowledge(str(notice_sha256), now=self._clock())
            self._start(shadow, ack)
            self._write_json(self._state_path, {"active": True, "paused": False})
            self.reconcile_background()
        self._emit_state()
        return self.status()

    def resume(self) -> bool:
        """Turn shadow mode back on at engine start if the person left it on.

        Whatever an earlier run left (after a crash, or from an older build)
        is erased first, so each run starts with an empty buffer and a new
        key. It needs a standing acknowledgement of the current notice; a
        changed notice must be acknowledged again. A pause carries over.
        """

        self._discard_leftovers()
        state = self._read_json(self._state_path, {})
        if not state.get("active"):
            return False
        try:
            shadow = _capture_shadow()
            ack = self._ledger().current()
            self._check_location()
        except ShadowModeUnavailable:
            ack = None
        except ValueError as exc:  # ShadowStorageRefused
            logger.warning("shadow mode can't resume here: {}", type(exc).__name__)
            ack = None
        if ack is None:
            # It was left on, but can't come back on: the notice changed, this
            # Capture has no shadow mode, or the folder is synced. Don't leave
            # anything behind waiting for a resume that will never happen.
            logger.info("shadow mode can't resume; deleting what it kept")
            self.purge_and_disable()
            return False
        with self._lock:
            self._start(shadow, ack)
            if state.get("paused"):
                self._observer.pause()
            self.reconcile_background()
        self._emit_state()
        return True

    def _discard_leftovers(self) -> None:
        """Erase a buffer and key that no running observer owns."""

        with self._lock:
            if self._observer is not None:
                return
            for folder in {self.dir, self._legacy_dir}:
                for name in _BUFFER_FILES:
                    try:
                        (folder / name).unlink()
                    except FileNotFoundError:
                        pass
            if self._legacy_dir != self.dir and self._legacy_dir.is_dir():
                shutil.rmtree(self._legacy_dir, ignore_errors=True)
            self._purge_without_observer()

    def _start(self, shadow: Any, ack: Any) -> None:
        if self._observer is not None and self._observer.enabled:
            return
        config = shadow.ShadowConfig(
            enabled=True,
            store_path=self.dir / "buffer.db",
            work_domains=frozenset(self.work_domains()),
        )
        self._observer = shadow.ShadowObserver(
            config,
            acknowledgement=ack,
            notifier=_Notifier(self),
            suppression=shadow.SuppressionList(self.dir / "ignored.json"),
            key_store=self._key_store,
            clock=self._clock,
        )
        if self._autostart:
            self._start_scanner()
        if not self._atexit_registered:
            self._atexit_registered = True
            atexit.register(_close_at_exit, weakref.ref(self))

    def turn_off(self) -> dict[str, Any]:
        """Turn shadow mode off: erase the buffer, its key, and any drafts.

        The acknowledgement and the ignore list stay. Turning it back on
        still goes through the notice.
        """

        self._stop_scanner()
        with self._lock:
            # Under the lock and with no observer, so a policy refresh or
            # another command can't start a worker again after this.
            observer, self._observer = self._observer, None
            self._stop_background_worker()
            key_deleted = True
            if observer is not None:
                key_deleted = observer.shutdown() is not False
            self._pending.clear()
            shutil.rmtree(self._drafts_dir, ignore_errors=True)
            for name in _BUFFER_FILES:
                try:
                    (self.dir / name).unlink()
                except FileNotFoundError:
                    pass
            if not key_deleted or observer is None:
                key_deleted = self._purge_without_observer()
            self._write_json(self._state_path, {"active": False})
        self._emit_state()
        return {**self.status(), "key_deleted": key_deleted}

    def pause(self) -> dict[str, Any]:
        """Stop recording until :meth:`unpause`. Typing in progress is dropped."""

        with self._lock:
            if self._observer is None or not self._observer.enabled:
                raise RuntimeError("shadow mode is off")
            self._stop_background_worker()
            self._observer.pause()
            self._write_json(self._state_path, {"active": True, "paused": True})
        self._emit_state()
        return self.status()

    def unpause(self) -> dict[str, Any]:
        with self._lock:
            if self._observer is None or not self._observer.enabled:
                raise RuntimeError("shadow mode is off")
            self._observer.unpause()
            self._write_json(self._state_path, {"active": True, "paused": False})
            self.reconcile_background()
        self._emit_state()
        return self.status()

    def purge(self) -> dict[str, Any]:
        """Erase what shadow mode and Discovery kept, and go on with new keys.

        Drafts a person saved and the ignore list stay. The worker stops first
        and starts again afterwards, if it was on.
        """

        with self._lock:
            self._stop_background_worker()
            key_deleted = True
            self._pending.clear()
            observer = self._observer
            if observer is not None and observer.enabled:
                ack, paused = observer.acknowledgement, observer.paused
                key_deleted = observer.shutdown() is not False
                self._observer = None
                for name in _BUFFER_FILES:
                    try:
                        (self.dir / name).unlink()
                    except FileNotFoundError:
                        pass
                self._start(_capture_shadow(), ack)
                if paused:
                    self._observer.pause()
            result = self.discovery.purge()
            self.reconcile_background()
        self._emit_state()
        return {**result, "shadow_purged": True, "key_deleted": key_deleted}

    def purge_and_disable(self) -> dict[str, Any]:
        """Delete everything shadow mode and Discovery kept, record the
        revocation, and turn both off."""

        self._stop_scanner()
        with self._lock:
            # Under the lock and with no observer, so a policy refresh or
            # another command can't start a worker again after this.
            observer, self._observer = self._observer, None
            self._stop_background_worker()
            if observer is not None:
                key_deleted = observer.purge_and_disable() is not False
            else:
                key_deleted = self._purge_without_observer()
            if self.discovery.get_policy()["tier"] != "L0_off":
                self.discovery.set_policy(tier="L0_off")
            self.discovery.purge()
            self._pending.clear()
            shutil.rmtree(self._drafts_dir, ignore_errors=True)
            for name in (*_BUFFER_FILES, "ignored.json"):
                try:
                    (self.dir / name).unlink()
                except FileNotFoundError:
                    pass
            try:
                self._ledger().revoke(now=self._clock())
            except ShadowModeUnavailable:
                pass
            self._write_json(self._state_path, {"active": False})
        self._emit_state()
        # The buffer is gone either way. If the keychain refused to delete the
        # key, say so: it's retried on the next start, but it isn't gone yet.
        return {**self.status(), "key_deleted": key_deleted}

    def _purge_without_observer(self) -> bool:
        try:
            from openadapt_capture.shadow.keys import destroy_keys
        except Exception:
            return True  # no shadow mode, so no key was ever made here
        return bool(destroy_keys(self._key_store))

    # ------------------------------------------------------------- settings

    def set_work_domains(self, domains: list[str]) -> dict[str, Any]:
        """Replace the local work-domain allowlist. Applies from now on."""

        shadow = _capture_shadow()
        from openadapt_capture.shadow.config import normalize_domain

        if not isinstance(domains, list):
            raise ValueError("domains must be a list of domain names")
        cleaned = sorted({normalize_domain(d) for d in domains if str(d).strip()})
        with self._lock:
            self._write_json(self._domains_path, cleaned)
            if self._observer is not None and self._observer.enabled:
                ack = self._observer.acknowledgement
                paused = self._observer.paused
                # The new allowlist starts a new buffer; the old one is erased.
                self._observer.shutdown()
                self._observer = None
                self._start(shadow, ack)
                if paused:
                    self._observer.pause()
        self._emit_state()
        return self.status()

    # ------------------------------------------------------------- prompts

    def _offer(self, payload: dict[str, Any]) -> None:
        self._pending[payload["motif_id"]] = payload
        self._emit(PROMPT_EVENT, dict(payload))

    def scan(self) -> list[dict[str, Any]]:
        with self._lock:
            if self._observer is None or not self._observer.enabled:
                return []
            prompts = self._observer.scan()
        return [p.payload() for p in prompts]

    def decide(self, motif_id: str, action: str) -> dict[str, Any]:
        """Answer one prompt. Review draft saves the export locally; Ignore
        suppresses the task. Neither runs anything."""

        with self._lock:
            if self._observer is None or not self._observer.enabled:
                raise RuntimeError("shadow mode is off")
            export = self._observer.decide(str(motif_id), str(action))
            self._pending.pop(str(motif_id), None)
            result: dict[str, Any] = {"motif_id": motif_id, "action": action}
            if export is not None:
                ensure_private_dir(self._drafts_dir, root=self.dir)
                path = self._drafts_dir / f"{export['motif_id']}.episodes.json"
                _write_private(path, json.dumps(export, indent=1, sort_keys=True))
                result.update(
                    {
                        "draft_path": str(path),
                        "episodes": len(export["episodes"]),
                        "next": (
                            "This is a draft, not an automation. Record the task "
                            "to start; a person reviews and admits it before it can run."
                        ),
                    }
                )
        self._emit_state()
        return result

    # ------------------------------------------------------------- source

    def live_tap(self) -> Any:
        """A live tap for the next recording, or None while shadow mode is off."""

        with self._lock:
            if self._observer is None or not self._observer.enabled:
                return None
            from openadapt_capture.live import LiveEventTap

            shadow = _capture_shadow()
            return LiveEventTap(shadow.RecorderShadowBridge(_CurrentObserver(self))).start()

    # ------------------------------------------------------------- scanner

    def _start_scanner(self) -> None:
        if self._scanner is not None and self._scanner.is_alive():
            return
        self._stop.clear()

        def loop() -> None:
            while not self._stop.wait(self._scan_interval_s):
                try:
                    # Signing in or out changes which policy applies.
                    self.reconcile_background()
                    self.scan()
                except Exception as exc:
                    logger.warning("shadow scan failed: {}", type(exc).__name__)

        self._scanner = threading.Thread(target=loop, name="shadow-scan", daemon=True)
        self._scanner.start()

    def _stop_scanner(self) -> None:
        self._stop.set()
        scanner, self._scanner = self._scanner, None
        if scanner is not None:
            scanner.join(timeout=2.0)

    def _emit_state(self) -> None:
        try:
            self._emit(STATE_EVENT, self.status())
        except Exception as exc:
            logger.warning("shadow state event failed: {}", type(exc).__name__)

    def close(self) -> None:
        """Clean exit: erase the buffer and its key. Safe to call twice.

        Shadow mode stays on in ``state.json``, so the next start begins a
        new, empty buffer. Drafts and the ignore list stay.
        """

        self._stop_scanner()
        with self._lock:
            # Under the lock and with no observer, so a policy refresh or
            # another command can't start a worker again after this.
            observer, self._observer = self._observer, None
            self._stop_background_worker()
            if observer is not None:
                try:
                    observer.shutdown()
                except Exception as exc:
                    logger.warning("shadow shutdown failed: {}", type(exc).__name__)
                for name in _BUFFER_FILES:
                    try:
                        (self.dir / name).unlink()
                    except OSError:
                        pass
