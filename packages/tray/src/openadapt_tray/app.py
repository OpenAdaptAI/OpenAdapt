"""Main system tray application for OpenAdapt.

The tray is a lightweight status mirror + launcher. It owns no business logic:

* recording/compile actions are commands sent to the **desktop app** over a
  loopback socket (discovered via ``~/.openadapt/desktop_ipc.json``);
* the **break badge** is polled from the hosted control plane's
  needs-attention count endpoint;
* the desktop app is the source of truth for all state — the tray renders it.

When the desktop app is not connected, the tray also watches local Capture
recorders (see :mod:`openadapt_tray.capture_watch`), so a recording started by
``openadapt-flow record`` or ``capture record`` still shows in the menu bar.
On macOS, Start Recording then runs ``openadapt-flow record`` itself
(:mod:`openadapt_tray.local_record`).
"""

import atexit
import sys
import threading
import webbrowser
from datetime import UTC

import pystray

from openadapt_tray import capture_watch, local_record, telemetry
from openadapt_tray.capture_watch import CaptureEvent, CaptureWatcher
from openadapt_tray.config import ConfigLoadError, TrayConfig
from openadapt_tray.desktop import DesktopLaunchError, launch_native_desktop
from openadapt_tray.hosted import (
    CountResult,
    HostedPoller,
    InvalidCountPayload,
    route_break_click,
)
from openadapt_tray.icons import IconManager
from openadapt_tray.ipc import IPCClient, IPCMessageType
from openadapt_tray.local_record import LocalRecorder, LocalRecordError, LocalRun
from openadapt_tray.menu import MenuBuilder
from openadapt_tray.notifications import NotificationManager
from openadapt_tray.platform import get_platform_handler
from openadapt_tray.platform.base import DialogUnavailableError
from openadapt_tray.shortcuts import HotkeyManager
from openadapt_tray.state import (
    LANE_BYOC,
    LANE_CLOUD,
    AppState,
    CredentialStatus,
    StateManager,
    SyncState,
    TrayState,
)


class TrayApplication:
    """Main system tray application."""

    def __init__(self, config: TrayConfig | None = None):
        """Initialize the tray application.

        Args:
            config: Optional configuration. If None, loads from file or defaults.
        """
        # An unreadable tray.json must not quietly become "default settings" --
        # the default lane is "cloud", and a byoc install silently moved onto
        # the hosted route is exactly the kind of wrong-but-confident state the
        # tray exists to expose. Keep the error and tell the user in run().
        self._config_error: ConfigLoadError | None = None
        if config is not None:
            self.config = config
        else:
            self.config, self._config_error = TrayConfig.load_or_defaults()
        self.state = StateManager()
        self.platform = get_platform_handler()

        # Seed the deployment lane from config so break-click routing is correct
        # before the desktop first reports it.
        self.state.set_deployment_lane(self.config.deployment_lane)

        # Initialize components
        self.icons = IconManager()
        self.notifications = NotificationManager()
        self.menu_builder = MenuBuilder(self)
        self.hotkeys: HotkeyManager | None = (
            HotkeyManager(self.config.hotkeys) if self.config.enable_hotkeys else None
        )

        # IPC client — configured from the desktop discovery file when present.
        self.ipc = IPCClient.from_discovery() or IPCClient(
            port=self.config.desktop_ipc_port or IPCClient.DEFAULT_PORT,
        )

        # Cloud needs-attention poller (started in run()).
        self.hosted = HostedPoller(
            config=self.config,
            on_count=self._on_hosted_count,
            notifier=self.notifications,
            on_break_clicked=self.open_needs_attention,
            on_credential=self._on_hosted_credential,
            on_credential_clicked=self.login,
            set_offline=self._on_hosted_offline,
        )

        # Local recorders started without the desktop app (started in run()).
        self.capture_watch = CaptureWatcher(self._on_capture_event)
        self.local_recorder = LocalRecorder()
        # The local recorder session the tray is showing, if any.
        self._watched_session: str | None = None
        # A tray-started recording runs in its own session. If the tray exits
        # without stopping it, it would keep recording with no cue.
        atexit.register(self.local_recorder.interrupt_if_running)

        # Anonymous usage stats: on by default. `openadapt telemetry off` stops them.
        self.usage_session = telemetry.new_session(self._usage_origin)

        # Create tray icon
        self.icon = pystray.Icon(
            name="openadapt",
            icon=self.icons.get(TrayState.IDLE),
            title="OpenAdapt",
            menu=self.menu_builder.build(),
        )

        # Set tray icon reference for Windows notifications
        self.notifications.set_tray_icon(self.icon)

        # Register state change handler
        self._last_notified_tray_state = self.state.current.state
        self._previous_tray_state = self.state.current.state
        self.state.add_listener(self._on_state_change)

        # Register IPC handlers
        self._setup_ipc_handlers()

        # Register hotkey handlers only when explicitly opted in
        if self.hotkeys is not None:
            self._setup_hotkeys()

    def _usage_origin(self) -> str:
        """The tray has its own control plane setting in tray.json."""
        if self._config_error or not isinstance(self.config.hosted_url, str):
            raise ValueError("Cannot read the tray's control plane")
        return self.config.hosted_url

    def _setup_hotkeys(self) -> None:
        """Configure global hotkeys."""
        if self.hotkeys is None:
            return
        self.hotkeys.register(
            self.config.hotkeys.toggle_recording,
            self._toggle_recording,
        )
        self.hotkeys.register(
            self.config.hotkeys.open_dashboard,
            self.open_desktop_app,
        )

        # Register triple-ctrl for stop recording (legacy compatibility)
        if self.config.stop_on_triple_ctrl:
            self.hotkeys.register(
                "<ctrl>+<ctrl>+<ctrl>",
                self._stop_recording_if_active,
            )

    def _setup_ipc_handlers(self) -> None:
        """Configure IPC message handlers (desktop → tray events)."""
        self.ipc.register_handler(
            IPCMessageType.RECORDING_STARTED,
            self._on_ipc_recording_started,
        )
        self.ipc.register_handler(
            IPCMessageType.RECORDING_STOPPED,
            self._on_ipc_recording_stopped,
        )
        self.ipc.register_handler(
            IPCMessageType.RECORDING_ERROR,
            self._on_ipc_recording_error,
        )
        self.ipc.register_handler(
            IPCMessageType.STATUS_UPDATE,
            self._on_ipc_status_update,
        )
        self.ipc.register_handler(
            IPCMessageType.COMPILE_PROGRESS,
            self._on_ipc_compile_progress,
        )
        self.ipc.register_handler(
            IPCMessageType.SYNC_STATE,
            self._on_ipc_sync_state,
        )
        self.ipc.register_handler(
            IPCMessageType.BREAK_COUNT,
            self._on_ipc_break_count,
        )

    def _on_state_change(self, state: AppState) -> None:
        """Handle state changes.

        Args:
            state: New application state.
        """
        # Update icon (with break badge when automations need attention).
        self.icon.icon = self.icons.get(state.state, break_count=state.break_count)
        self.icon.title = self._icon_title(state)

        # Update menu
        self.icon.menu = self.menu_builder.build()

        # Show notification if appropriate
        previous = self._previous_tray_state
        self._previous_tray_state = state.state
        telemetry.recording_transition(previous, state.state)
        if self.config.show_notifications:
            self._show_state_notification(state, previous=previous)

    @staticmethod
    def _icon_title(state: AppState) -> str:
        """Return the icon tooltip for the recording lifecycle."""
        titles = {
            TrayState.RECORDING_STARTING: "OpenAdapt: starting the recorder",
            TrayState.RECORDING: "OpenAdapt: recording",
            TrayState.RECORDING_STOPPING: "OpenAdapt: saving the recording",
            TrayState.COMPILING: "OpenAdapt: compiling",
            TrayState.ERROR: "OpenAdapt: recording problem",
        }
        return titles.get(state.state, "OpenAdapt")

    def _show_state_notification(
        self, state: AppState, previous: TrayState | None = None
    ) -> None:
        """Show notification for recording-lifecycle transitions.

        Args:
            state: Current application state.
            previous: The lifecycle state before this one, when known.
        """
        if state.state == self._last_notified_tray_state:
            return

        # IDLE after a start that never reached RECORDING is not a saved
        # capture. Saying "Capture saved" there was a false success.
        if state.state == TrayState.IDLE and previous not in (
            None,
            TrayState.RECORDING,
            TrayState.RECORDING_STOPPING,
            TrayState.COMPILING,
        ):
            self._last_notified_tray_state = state.state
            return

        messages = {
            TrayState.RECORDING: (
                "Recording Started",
                f"Capturing: {state.current_capture or 'session'}",
            ),
            TrayState.COMPILING: (
                "Compiling",
                f"Building a workflow from: {state.current_capture or 'recording'}",
            ),
            TrayState.IDLE: (
                "Recording Stopped",
                f"Saved: {state.current_capture}"
                if state.current_capture
                else "Capture saved",
            ),
            TrayState.ERROR: ("Error", state.error_message or "An error occurred"),
        }

        if state.state not in messages:
            self._last_notified_tray_state = state.state
            return

        title, body = messages[state.state]
        delivered = self.notifications.show(
            title,
            body,
            duration_ms=self.config.notification_duration_ms,
        )
        if delivered:
            self._last_notified_tray_state = state.state

    def _toggle_recording(self) -> None:
        """Toggle recording state."""
        if self.state.current.can_start_recording():
            self.start_recording()
        elif self.state.current.can_stop_recording():
            self.stop_recording()

    def _stop_recording_if_active(self) -> None:
        """Stop recording if currently active (for triple-ctrl)."""
        if self.state.current.can_stop_recording():
            self.stop_recording()

    # --- desktop connection -------------------------------------------------

    def ensure_desktop_connection(self, report_missing: bool = True) -> bool:
        """Ensure the tray is connected to the desktop loopback socket.

        If the desktop app is not running (no discovery file / unreachable),
        launch it, wait briefly for the discovery file, then connect.

        Returns:
            True if connected.
        """
        if self.ipc.is_connected():
            return True

        # Try discovery + connect first (desktop may already be up).
        if self.ipc.refresh_from_discovery() and self.ipc.connect():
            return True

        # Desktop not running — launch it, then poll for the discovery file.
        if not self._launch_desktop_app(report_missing=report_missing):
            return False
        for _ in range(20):  # ~10s
            if self.ipc.refresh_from_discovery() and self.ipc.connect():
                return True
            threading.Event().wait(0.5)

        return False

    def _launch_desktop_app(self, report_missing: bool = True) -> bool:
        """Launch the installed native desktop application."""
        try:
            launch_native_desktop()
        except DesktopLaunchError as e:
            if report_missing:
                self.notifications.show(
                    "Desktop app not found",
                    "Install the OpenAdapt desktop app to record and manage workflows.",
                )
            print(f"Failed to launch desktop app: {e}")
            return False
        except Exception as e:
            print(f"Failed to launch desktop app: {e}")
            return False
        return True

    # --- recording actions (delegated to the desktop over IPC) --------------

    def start_recording(self, name: str | None = None) -> None:
        """Start a new capture session via the desktop app.

        Args:
            name: Optional name for the capture. If None, prompts the user.
        """
        if not self.state.current.can_start_recording():
            return
        self.usage_session.touch()

        # Prompt for name if not provided
        if name is None and self.config.use_native_dialogs:
            try:
                name = self.platform.prompt_input(
                    "New Recording",
                    "Enter a name for this capture:",
                )
            except DialogUnavailableError as e:
                print(f"Could not show the capture-name dialog: {e}")
                self.notifications.show(
                    "Could not start recording",
                    "No naming dialog was available; recording was not started.",
                )
                return
            if not name or not name.strip():
                return  # User cancelled or left blank

        # Use default name if still not set
        if not name:
            from datetime import datetime

            # The default name is shown to the user next to their other
            # captures, so it stays in LOCAL time -- made explicit rather than
            # leaning on a naive `datetime.now()`.
            local_now = datetime.now(tz=UTC).astimezone()
            name = local_now.strftime("capture_%Y%m%d_%H%M%S")

        self.state.transition(TrayState.RECORDING_STARTING, current_capture=name)

        # Connect + dispatch on a background thread (launching the desktop app
        # may take a few seconds).
        threading.Thread(
            target=self._dispatch_start_recording,
            args=(name,),
            daemon=True,
        ).start()

    def _dispatch_start_recording(self, name: str) -> None:
        """Ensure the desktop is up and send the start-recording command.

        Without the desktop app, record locally with ``openadapt-flow record``
        when this platform supports it.
        """
        local = self._can_record_locally()
        if not self.ensure_desktop_connection(report_missing=not local):
            if local:
                self._start_local_recording(name)
                return
            self.state.transition(
                TrayState.ERROR,
                error_message="Could not reach the desktop app to start recording.",
            )
            return
        if not self.ipc.send_start_recording(name):
            self.state.transition(
                TrayState.ERROR,
                error_message="Failed to send start-recording command.",
            )
        # The desktop confirms via a RECORDING_STARTED event.

    def stop_recording(self) -> None:
        """Stop the current capture session.

        A tray-owned ``openadapt-flow record`` gets Ctrl-C (SIGINT). Another
        local recorder is stopped through its control channel. Otherwise the
        desktop app is asked to stop.
        """
        if not self.state.current.can_stop_recording():
            return

        self.state.transition(TrayState.RECORDING_STOPPING)
        if self.local_recorder.is_running():
            threading.Thread(
                target=self._stop_local_run,
                args=(self.local_recorder.current,),
                daemon=True,
            ).start()
            # The capture watcher reports the outcome.
            return
        if self._watched_session is not None and not self.ipc.is_connected():
            threading.Thread(
                target=self._stop_watched_session,
                args=(self._watched_session,),
                daemon=True,
            ).start()
            return
        if not self.ipc.send_stop_recording():
            self.state.transition(
                TrayState.ERROR,
                error_message="Failed to send stop-recording command.",
            )
        # The desktop confirms via RECORDING_STOPPED (then COMPILE_PROGRESS).

    # --- local recorders (no desktop app) -----------------------------------

    def _can_record_locally(self) -> bool:
        """Return True when Start Recording can run ``openadapt-flow record``.

        The watcher must be available too: without it the tray could start a
        recording but never say when it is ready.
        """
        return (
            self.config.watch_local_recorders
            and self.capture_watch.available()
            and self.local_recorder.available()
        )

    def _start_local_recording(self, name: str) -> None:
        """Run ``openadapt-flow record`` and reap it on a background thread."""
        try:
            run = self.local_recorder.start(name, self.config.get_captures_path())
        except (LocalRecordError, OSError) as e:
            self.state.transition(TrayState.ERROR, error_message=str(e))
            return
        # A session from before this start (for example one whose stop timed
        # out) must not keep the new recording's events from showing.
        self._watched_session = None
        print(f"Recording with openadapt-flow into {run.output_dir}")
        self.state.transition(
            TrayState.RECORDING_STARTING, current_capture=run.output_dir.name
        )
        threading.Thread(
            target=self._reap_local_recording, args=(run,), daemon=True
        ).start()

    def _reap_local_recording(self, run: LocalRun) -> None:
        """Report how a tray-owned ``openadapt-flow record`` ended.

        The watcher reports the capture's own outcome. This catches what it
        cannot see: a command that fails before the recorder starts, or a
        conversion that fails after the capture was saved.
        """
        code = run.wait()
        # Report the capture's own outcome first. The process has exited, so
        # one more poll sees its recorder end (or crash). Dispatch is ordered
        # with the watcher thread, so a late "saved" cannot overwrite the
        # conversion failure below.
        self.capture_watch.poll_and_dispatch()
        if run is not self.local_recorder.current:
            return  # A newer recording started; this result is stale.
        current = self.state.current.state
        if code == 0:
            # flow wrote the recording. Leave a state the watcher missed.
            if current in (TrayState.RECORDING_STARTING, TrayState.RECORDING_STOPPING):
                self.state.transition(
                    TrayState.IDLE, current_capture=run.output_dir.name
                )
            return
        if current == TrayState.ERROR:
            return
        if run.capture_saved:
            message = (
                "The capture was saved, but openadapt-flow could not convert "
                f"it (exit code {code}). See {run.log_path}."
            )
        else:
            message = (
                f"openadapt-flow record exited with code {code}. See {run.log_path}."
            )
        self.state.transition(TrayState.ERROR, error_message=message)

    # Ctrl-C deadlines for a tray-started recording. On quit the tray waits
    # in place, so the deadline is shorter.
    LOCAL_STOP_TIMEOUT_S = 30.0
    LOCAL_QUIT_TIMEOUT_S = 15.0
    LOCAL_TERMINATE_TIMEOUT_S = 5.0

    def _stop_local_run(self, run: LocalRun, timeout_s: float | None = None) -> str:
        """Stop a tray-started recording within a deadline.

        Ctrl-C, then terminate, then kill (see ``LocalRun.stop_within``). If
        the recorder had to be forced, say so: the capture is not trustworthy.
        """
        outcome = run.stop_within(
            self.LOCAL_STOP_TIMEOUT_S if timeout_s is None else timeout_s,
            self.LOCAL_TERMINATE_TIMEOUT_S,
        )
        messages = {
            local_record.STOP_TERMINATED: (
                "The recorder ignored Ctrl-C, so the tray terminated it. "
                "The capture may be incomplete."
            ),
            local_record.STOP_KILLED: (
                "The recorder ignored Ctrl-C and a terminate request, so the "
                "tray killed it. The capture is incomplete."
            ),
            local_record.STOP_STILL_RUNNING: (
                "The recorder did not stop, even after it was killed. Check for an "
                "openadapt-flow record process and end it."
            ),
        }
        message = messages.get(outcome)
        if message is not None:
            self.state.transition(
                TrayState.ERROR,
                current_capture=run.output_dir.name,
                error_message=f"{message} See {run.log_path}.",
            )
        return outcome

    def _stop_watched_session(self, session_id: str) -> None:
        """Stop a recorder the tray did not start, via its control channel."""
        try:
            self.capture_watch.stop_session(session_id)
        except Exception as e:
            if self._watched_session == session_id:
                self._watched_session = None
            self.state.transition(
                TrayState.ERROR,
                error_message=f"The recorder did not stop cleanly: {e}",
            )
        # Success is reported by the watcher's ENDED event.

    def _on_capture_event(self, event: CaptureEvent) -> None:
        """Show a local recorder's lifecycle.

        The tray's own ``openadapt-flow record`` is always shown, even if the
        desktop app connects while it runs, and while it runs nothing else is.
        Other recorders are shown only while the desktop is not connected
        (the desktop reports its own over IPC), the first one seen until it
        ends.
        """
        owned = self.local_recorder.owns(event.capture_dir)
        if owned:
            self.local_recorder.current.recorder_stage = event.kind
        watched = event.session_id == self._watched_session
        if not owned and not watched:
            if self.ipc.is_connected() or self.local_recorder.is_running():
                return
            if self._watched_session is not None:
                return

        if event.kind == capture_watch.ENDED:
            self._watched_session = None
            if event.outcome == capture_watch.OUTCOME_COMPLETE:
                if owned:
                    self.local_recorder.current.capture_saved = True
                self.state.transition(TrayState.IDLE, current_capture=event.name)
            elif event.outcome == capture_watch.OUTCOME_FAILED:
                self.state.transition(
                    TrayState.ERROR,
                    current_capture=event.name,
                    error_message=(
                        f"Recording {event.name} was not saved ({event.error_code})."
                    ),
                )
            else:
                self.state.transition(
                    TrayState.ERROR,
                    current_capture=event.name,
                    error_message=(
                        f"Recording {event.name} ended, but its result could "
                        f"not be read ({event.error_code})."
                    ),
                )
            return

        self._watched_session = event.session_id
        lifecycle = {
            capture_watch.STARTING: TrayState.RECORDING_STARTING,
            capture_watch.READY: TrayState.RECORDING,
            capture_watch.STOPPING: TrayState.RECORDING_STOPPING,
        }
        new_state = lifecycle.get(event.kind)
        if new_state is not None and new_state != self.state.current.state:
            self.state.transition(new_state, current_capture=event.name)

    # --- quick actions ------------------------------------------------------

    def open_desktop_app(self) -> None:
        """Open (or focus) the desktop app's workflow library."""
        self.usage_session.touch()
        telemetry.opened("desktop_app")
        if self.ipc.is_connected():
            if not self.ipc.send_open_workflow_library():
                self._report_desktop_open_failure()
            return
        # Not connected — launch/connect, then ask it to open the library.
        threading.Thread(
            target=self._open_desktop_app_async,
            daemon=True,
        ).start()

    def _open_desktop_app_async(self) -> None:
        """Background helper for :meth:`open_desktop_app`."""
        if self.ensure_desktop_connection():
            if not self.ipc.send_open_workflow_library():
                self._report_desktop_open_failure()
        else:
            self._report_desktop_open_failure()

    def _report_desktop_open_failure(self) -> None:
        """Report that the workflow-library command did not reach the desktop."""
        self.notifications.show(
            "Could not open the desktop app",
            "The tray could not send the workflow-library command.",
        )

    def open_cloud_dashboard(self) -> bool:
        """Open the hosted cloud dashboard in the system browser."""
        self.usage_session.touch()
        telemetry.opened("cloud_dashboard")
        return self._open_browser(
            self.config.hosted_url,
            "Could not open the cloud dashboard",
        )

    def open_needs_attention(self) -> bool:
        """Route a needs-attention click by deployment lane (§3c).

        On the byoc lane the click only ever opens Teach in the desktop app.
        When the desktop is not connected, the tray starts it on a background
        thread and sends the command once it connects.

        Returns:
            False when nothing opened; the user is told rather than being left
            in front of an unchanged screen. True when something opened, or
            when a byoc click started the desktop app (that thread reports its
            own failure).
        """
        self.usage_session.touch()
        telemetry.opened("needs_attention")
        lane = self._needs_attention_lane()
        if lane == LANE_BYOC and not self.ipc.is_connected():
            threading.Thread(target=self._open_teach_async, daemon=True).start()
            return True
        routed = route_break_click(
            self.config,
            ipc_client=self.ipc if self.ipc.is_connected() else None,
            lane=lane,
        )
        if not routed:
            self._report_needs_attention_failure(lane)
        return routed

    def _needs_attention_lane(self) -> str:
        """Return the lane a needs-attention click routes for.

        Either tray.json or the desktop's status report can put this machine on
        the byoc lane. Either one is enough, so a disagreement keeps the click
        local instead of sending it to the hosted dashboard.
        """
        if self.config.deployment_lane == LANE_BYOC or self.state.current.is_byoc():
            return LANE_BYOC
        return LANE_CLOUD

    def _open_teach_async(self) -> None:
        """Start the desktop app if needed, then open Teach (byoc lane)."""
        if self.ensure_desktop_connection() and route_break_click(
            self.config,
            ipc_client=self.ipc,
            lane=LANE_BYOC,
        ):
            return
        self._report_needs_attention_failure(LANE_BYOC)

    def _report_needs_attention_failure(self, lane: str) -> None:
        """Tell the user that a needs-attention click opened nothing."""
        if lane == LANE_BYOC:
            self.notifications.show(
                "Could not open Teach",
                "Open the OpenAdapt desktop app to review the automations that "
                "need attention. On the byoc lane the tray does not open the "
                "cloud dashboard.",
            )
            return
        self.notifications.show(
            "Could not open needs-attention",
            "No browser could be opened. "
            f"Open {self.config.hosted_url.rstrip('/')}/dashboard manually.",
        )

    def login(self) -> bool:
        """Start the hosted login flow.

        The tray does not implement auth; it opens the ingest-token settings
        page (the desktop app owns the interactive providers) so the user can
        mint/paste a token that lands in the shared keychain.
        """
        self.usage_session.touch()
        telemetry.sign_in_started()
        return self._open_browser(
            f"{self.config.hosted_url.rstrip('/')}/dashboard/settings/ingest",
            "Could not open login settings",
        )

    def _open_browser(self, url: str, failure_title: str) -> bool:
        """Open a URL and keep a missing browser distinct from a successful open."""
        try:
            if webbrowser.open(url):
                return True
        except Exception as e:
            print(f"Failed to open {url}: {e}")
        self.notifications.show(
            failure_title,
            f"No usable browser opened. Open {url} manually.",
        )
        return False

    def pause_sync(self) -> bool:
        """Ask the desktop to pause the upload/sync queue."""
        if not self.ipc.is_connected() or not self.ipc.send_pause_sync():
            self.notifications.show(
                "Could not pause sync",
                "The desktop app did not accept the pause command.",
            )
            return False
        self.state.set_sync_state(SyncState.PAUSED)
        telemetry.sync_changed()
        return True

    def resume_sync(self) -> bool:
        """Ask the desktop to resume the upload/sync queue."""
        if not self.ipc.is_connected() or not self.ipc.send_resume_sync():
            self.notifications.show(
                "Could not resume sync",
                "The desktop app did not accept the resume command.",
            )
            return False
        self.state.set_sync_state(SyncState.SYNCED)
        telemetry.sync_changed()
        return True

    def _report_config_error(self) -> None:
        """Tell the user when the tray is running on defaults it did not choose."""
        if self._config_error is None:
            return
        self.notifications.show(
            "Settings could not be read",
            f"{self._config_error} — running on default settings "
            f"(lane: {self.config.deployment_lane}).",
            urgency="critical",
        )

    # --- hosted poller callbacks --------------------------------------------

    def _on_hosted_count(self, result: CountResult) -> None:
        """Apply a needs-attention count from the cloud poller."""
        self.state.set_break_count(result.count)

    def _on_hosted_credential(self, credential: CredentialStatus) -> None:
        """Apply the privacy-safe credential status from the cloud poller."""
        self.state.set_credential_status(credential)

    def _on_hosted_offline(self, offline: bool) -> None:
        """Reflect the cloud poller's online/offline status on the sync channel."""
        if offline:
            self.state.set_sync_state(SyncState.OFFLINE)
        elif self.state.current.is_offline():
            # Recovered connectivity — clear the offline marker.
            self.state.set_sync_state(SyncState.SYNCED)

    # --- IPC event handlers (desktop → tray) --------------------------------

    def _on_ipc_recording_started(self, message) -> None:
        """Handle recording started IPC event."""
        data = message.data or {}
        self.state.transition(
            TrayState.RECORDING,
            current_capture=data.get("capture_id") or data.get("name"),
        )

    def _on_ipc_recording_stopped(self, message) -> None:
        """Handle recording stopped IPC event."""
        self.state.transition(TrayState.IDLE)

    def _on_ipc_recording_error(self, message) -> None:
        """Handle recording error IPC event."""
        data = message.data or {}
        self.state.transition(
            TrayState.ERROR,
            error_message=data.get("error", "Recording error"),
        )

    def _on_ipc_status_update(self, message) -> None:
        """Handle a full status update from the desktop (source of truth).

        Protocol v1 carries the canonical ``recording`` boolean and optional
        ``capture_id``. Hosted status fields remain orthogonal.
        """
        data = message.data or {}

        lane = data.get("deployment_lane")
        if lane in (LANE_CLOUD, LANE_BYOC):
            self.state.set_deployment_lane(lane)

        sync = data.get("sync_state")
        if sync is not None:
            self._apply_sync_state(sync)

        if "break_count" in data:
            self._apply_break_count(data.get("break_count"))

        recording = data.get("recording")
        if type(recording) is bool:
            self.state.transition(
                TrayState.RECORDING if recording else TrayState.IDLE,
                current_capture=(data.get("capture_id") if recording else None),
            )
            return

        # Compatibility with the pre-v1 status projection. Protocol v1 uses
        # the canonical ``recording`` boolean above.
        state_name = data.get("state")
        if isinstance(state_name, str):
            try:
                self.state.transition(TrayState[state_name.upper()])
            except KeyError:
                pass

    def _on_ipc_compile_progress(self, message) -> None:
        """Handle a compile-progress event (recording → workflow)."""
        data = message.data or {}
        state = str(data.get("state") or "").lower()
        capture_id = data.get("capture_id") or data.get("name")
        if state == "compiled":
            self.state.transition(TrayState.IDLE)
        elif state in {"failed", "review_failed"}:
            default_error = (
                "The action review could not open."
                if state == "review_failed"
                else "The recording could not be compiled."
            )
            self.state.transition(
                TrayState.ERROR,
                current_capture=capture_id,
                error_message=str(data.get("error") or default_error),
            )
        elif state == "compiling":
            self.state.transition(
                TrayState.COMPILING,
                current_capture=capture_id,
            )
        elif data.get("done") is True:
            # Compatibility with an older terminal projection.
            self.state.transition(TrayState.IDLE)

    def _on_ipc_sync_state(self, message) -> None:
        """Handle a sync-state event from the desktop."""
        data = message.data or {}
        self._apply_sync_state(data.get("state"))

    def _on_ipc_break_count(self, message) -> None:
        """Handle a break-count event pushed from the desktop."""
        data = message.data or {}
        self._apply_break_count(data.get("count"))

    def _apply_break_count(self, value: object) -> None:
        """Apply a validated count without turning an unreadable value into zero."""
        try:
            result = CountResult.from_payload({"count": value})
        except InvalidCountPayload as e:
            print(f"Ignored unusable IPC break count: {e}")
            return
        self.state.set_break_count(result.count)

    def _apply_sync_state(self, name: str | None) -> None:
        """Map a sync-state name from IPC onto the SyncState channel."""
        if not name:
            return
        mapping = {
            "synced": SyncState.SYNCED,
            "syncing": SyncState.SYNCING,
            "pushing": SyncState.SYNCING,
            "offline": SyncState.OFFLINE,
            "paused": SyncState.PAUSED,
        }
        sync = mapping.get(str(name).lower())
        if sync is not None:
            self.state.set_sync_state(sync)

    def run(self) -> None:
        """Run the application."""
        # Say it out loud before anything relies on the settings.
        self._report_config_error()

        # Start hotkey listener only when explicitly enabled
        if self.hotkeys is not None:
            self.hotkeys.start()

        # Platform-specific setup
        self.platform.setup()

        # Try to connect to the desktop IPC server (optional — non-blocking).
        try:
            if self.ipc.refresh_from_discovery() and self.ipc.connect():
                print("Connected to desktop app IPC")
            else:
                print("Desktop app not running — will launch on first action")
        except Exception as e:
            print(f"IPC connection failed: {e} - running in standalone mode")

        # Start the cloud needs-attention poller.
        self.hosted.start()

        # Watch recorders started without the desktop app.
        if self.config.watch_local_recorders and not self.capture_watch.start():
            print(
                "openadapt-capture 1.3.0 or later is not installed in the "
                "tray's environment (pip install 'openadapt-tray[capture]'); "
                "recordings started outside the desktop app will not show."
            )

        self.usage_session.open()

        # Run the tray icon (blocks)
        self.icon.run()

    def quit(self) -> None:
        """Quit the application."""
        # A tray-started recording may be alive in any state (starting, or
        # after an error). It must not outlive the tray, so wait here until it
        # has stopped capturing, escalating past the deadline.
        if self.local_recorder.is_running():
            self._stop_local_run(
                self.local_recorder.current, timeout_s=self.LOCAL_QUIT_TIMEOUT_S
            )
        elif self.state.current.is_recording():
            self.stop_recording()

        # Cleanup components
        self.hosted.stop()
        self.capture_watch.stop()
        if self.hotkeys is not None:
            self.hotkeys.stop()
        self.ipc.close()
        self.notifications.cleanup()
        self.platform.cleanup()

        # Stop tray icon
        self.icon.stop()
        self.usage_session.close()


def main() -> None:
    """Entry point for the tray application."""
    app = TrayApplication()
    try:
        app.run()
    except KeyboardInterrupt:
        app.quit()
    except Exception as e:
        print(f"Fatal error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
