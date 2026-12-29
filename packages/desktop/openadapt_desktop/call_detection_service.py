"""Desktop service for configuring and testing multi-signal enterprise call detection.

Stores non-secret signal preferences in ``<data_dir>/call_detection.json``
(mode 0600). OAuth bearer tokens for Microsoft Graph or Zoom presence are
referenced by environment variable name only (never written to disk).
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from openadapt_desktop.flow_features import FlowFeatureUnavailable, flow_feature
from openadapt_desktop.private_fs import ensure_private_dir, make_private_file

_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
GRAPH_PRESENCE_URL = "https://graph.microsoft.com/v1.0/me/presence"
ZOOM_PRESENCE_URL = "https://api.zoom.us/v2/users/me/presence_status"

_GRAPH_ACTIVE = frozenset({"InACall", "InAConferenceCall", "InAMeeting", "Presenting"})
_ZOOM_ACTIVE = frozenset({"In_A_Meeting", "On_A_Phone_Call", "Presenting", "Sharing_Screen"})

#: The approved voice copilots a person may list, and the longest name.
MAX_VOICE_COPILOTS = 32
MAX_VOICE_COPILOT_CHARS = 128

#: What a check of the signals can say about its own coverage.
ACTIVE_CALL = "active_call"
VERIFIED_CLEAR = "verified_clear"
INCOMPLETE_COVERAGE = "incomplete_coverage"
NO_COVERAGE = "no_coverage"

#: Presence answers that say the service doesn't know.
_UNKNOWN_PRESENCE = frozenset({"", "unknown", "presenceunknown"})
_VISUAL_UNSUPPORTED = "This version can't check for meeting controls on the screen."

ProcessNamesFn = Callable[[], Sequence[str]]
HttpGetFn = Callable[[str, Mapping[str, str], float], dict[str, Any]]


def _default_http_get(url: str, headers: Mapping[str, str], timeout_s: float) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=dict(headers), method="GET")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return dict(json.loads(resp.read().decode("utf-8")))


def _plain_error(exc: Exception) -> str:
    """Say what failed without the exception's text, which can hold the token."""

    if isinstance(exc, urllib.error.HTTPError):
        return f"The presence service answered with HTTP {exc.code}."
    return f"Couldn't read the presence service ({type(exc).__name__})."


def coverage_of(signals: Sequence[Mapping[str, Any]]) -> str:
    """How much the signals together establish. Only full coverage is clear."""

    if any(signal["active"] for signal in signals):
        return ACTIVE_CALL
    checked = [signal for signal in signals if signal["checked"]]
    if not checked:
        return NO_COVERAGE
    return VERIFIED_CLEAR if len(checked) == len(signals) else INCOMPLETE_COVERAGE


def clean_voice_copilots(names: Any) -> list[str]:
    """Return the app names to allow, or raise ``ValueError`` in plain words.

    Two spellings of one app (case, or a trailing ``.exe``) are one entry,
    because that is how the microphone check compares them.
    """

    if not isinstance(names, (list, tuple)):
        raise ValueError("Voice app names must be a list.")
    kept: dict[str, str] = {}
    for raw in names:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("Each voice app needs a name.")
        name = raw.strip()
        if len(name) > MAX_VOICE_COPILOT_CHARS or not name.isprintable():
            raise ValueError(
                f"A voice app name can have at most {MAX_VOICE_COPILOT_CHARS} printable characters."
            )
        if "/" in name or "\\" in name:
            raise ValueError("Enter the app's name, such as app.exe, not its folder path.")
        lowered = name.lower()
        key = lowered.removesuffix(".exe")
        if not key:
            raise ValueError("Each voice app needs a name.")
        kept.setdefault(key, name)
    if len(kept) > MAX_VOICE_COPILOTS:
        raise ValueError(f"You can list at most {MAX_VOICE_COPILOTS} voice apps.")
    return list(kept.values())


def _write_private_json(path: Path, payload: Mapping[str, Any]) -> None:
    ensure_private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
    make_private_file(tmp)
    os.replace(tmp, path)


class CallDetectionService:
    """Manages multi-signal call-pause settings and live adapter checks."""

    def __init__(
        self,
        data_dir: Path,
        *,
        http_get: HttpGetFn | None = None,
        graph_url: str = GRAPH_PRESENCE_URL,
        zoom_url: str = ZOOM_PRESENCE_URL,
        mic_provider: ProcessNamesFn | None = None,
        camera_provider: ProcessNamesFn | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self._config_path = self.data_dir / "call_detection.json"
        self._vault_path = self.data_dir / "presence_vault.json"
        self._http_get: HttpGetFn = http_get or _default_http_get
        self._graph_url = graph_url
        self._zoom_url = zoom_url
        self._mic_provider = mic_provider
        self._camera_provider = camera_provider

    def _load_vault(self) -> dict[str, str]:
        if not self._vault_path.exists():
            return {}
        try:
            loaded = json.loads(self._vault_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return {
                    k: str(v).strip()
                    for k, v in loaded.items()
                    if k in ("graph", "zoom") and isinstance(v, str) and v.strip()
                }
        except (OSError, ValueError):
            pass
        return {}

    def _resolve_token(self, provider: str, cfg: dict[str, Any]) -> tuple[str, str]:
        vault = self._load_vault()
        if vault.get(provider):
            return vault[provider], "in_app"
        env_key = str(cfg.get(f"{provider}_token_env") or "")
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            return env_val, "env"
        return "", "none"

    def set_presence_token(self, *, provider: str, token: str) -> dict[str, Any]:
        """Store a presence token in the local 0600 vault (never in call_detection.json)."""
        prov = str(provider or "").strip().lower()
        if prov not in ("graph", "zoom"):
            return {"ok": False, "error": "provider must be 'graph' or 'zoom'."}
        tok = str(token or "").strip()
        if len(tok) < 8:
            return {"ok": False, "error": "Token looks too short to be valid."}
        vault = self._load_vault()
        vault[prov] = tok
        _write_private_json(self._vault_path, vault)
        return {"ok": True, **self.get_config()}

    def clear_presence_token(self, *, provider: str) -> dict[str, Any]:
        prov = str(provider or "").strip().lower()
        if prov not in ("graph", "zoom"):
            return {"ok": False, "error": "provider must be 'graph' or 'zoom'."}
        vault = self._load_vault()
        vault.pop(prov, None)
        _write_private_json(self._vault_path, vault)
        return {"ok": True, **self.get_config()}

    def _load(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "host_audio_camera": True,
            "graph_presence_enabled": False,
            "graph_token_env": "OPENADAPT_GRAPH_ACCESS_TOKEN",
            "zoom_presence_enabled": False,
            "zoom_token_env": "OPENADAPT_ZOOM_ACCESS_TOKEN",
            "visual_call_controls": False,
            "pause_on_stale_required": True,
            "clear_hold_s": 15.0,
            "voice_copilot_allowlist": [],
        }
        if not self._config_path.exists():
            return defaults
        try:
            loaded = json.loads(self._config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return defaults
        if not isinstance(loaded, dict):
            return defaults
        out = dict(defaults)
        for k in defaults:
            if k in loaded:
                out[k] = loaded[k]
        try:
            out["voice_copilot_allowlist"] = clean_voice_copilots(out["voice_copilot_allowlist"])
        except ValueError:
            # A damaged list allows nothing, so runs pause more, not less.
            out["voice_copilot_allowlist"] = []
        hold = out["clear_hold_s"]
        if isinstance(hold, bool) or not isinstance(hold, (int, float)) or not 0 <= hold <= 300:
            # A run refuses to start on a hold it can't use.
            out["clear_hold_s"] = defaults["clear_hold_s"]
        return out

    def voice_copilots(self) -> list[str]:
        """The apps that may use the microphone without counting as a call."""

        return list(self._load()["voice_copilot_allowlist"])

    def run_environment(self) -> dict[str, str]:
        """The same signals the Settings check uses, for one run's process.

        Every value is set, an empty list and an empty token included, so
        nothing the engine inherited can add an exempt app or turn on a signal
        the person turned off. The tokens go only into the child process's
        environment. A Flow without these settings gets none of them.
        """

        try:
            presence = flow_feature("runtime.call_presence")
        except FlowFeatureUnavailable:
            return {}
        if not self._runs_use_settings(presence):
            return {}
        cfg = self._load()
        graph_token, _ = self._resolve_token("graph", cfg)
        zoom_token, _ = self._resolve_token("zoom", cfg)
        return {
            presence.VOICE_COPILOTS_ENV: json.dumps(cfg["voice_copilot_allowlist"]),
            presence.CALL_SIGNALS_ENV: json.dumps(
                {
                    "host_audio_camera": bool(cfg["host_audio_camera"]),
                    "graph_presence": bool(cfg["graph_presence_enabled"]),
                    "zoom_presence": bool(cfg["zoom_presence_enabled"]),
                    "pause_on_stale_required": bool(cfg["pause_on_stale_required"]),
                    "clear_hold_s": cfg["clear_hold_s"],
                },
                sort_keys=True,
            ),
            presence.GRAPH_TOKEN_ENV: graph_token if cfg["graph_presence_enabled"] else "",
            presence.ZOOM_TOKEN_ENV: zoom_token if cfg["zoom_presence_enabled"] else "",
        }

    @staticmethod
    def _runs_use_settings(presence: Any) -> bool:
        return all(
            hasattr(presence, name)
            for name in (
                "VOICE_COPILOTS_ENV",
                "CALL_SIGNALS_ENV",
                "GRAPH_TOKEN_ENV",
                "ZOOM_TOKEN_ENV",
            )
        )

    def _settings_reach_runs(self) -> bool:
        try:
            return self._runs_use_settings(flow_feature("runtime.call_presence"))
        except FlowFeatureUnavailable:
            return False

    def get_config(self) -> dict[str, Any]:
        cfg = self._load()
        graph_tok, graph_src = self._resolve_token("graph", cfg)
        zoom_tok, zoom_src = self._resolve_token("zoom", cfg)
        return {
            **cfg,
            "graph_token_present": bool(graph_tok),
            "graph_token_source": graph_src,
            "zoom_token_present": bool(zoom_tok),
            "zoom_token_source": zoom_src,
            "voice_copilots_reach_runs": self._settings_reach_runs(),
            "visual_call_controls_supported": False,
        }

    def set_config(
        self,
        *,
        host_audio_camera: bool | None = None,
        graph_presence_enabled: bool | None = None,
        graph_token_env: str | None = None,
        zoom_presence_enabled: bool | None = None,
        zoom_token_env: str | None = None,
        visual_call_controls: bool | None = None,
        pause_on_stale_required: bool | None = None,
        clear_hold_s: float | None = None,
        voice_copilot_allowlist: list[str] | None = None,
    ) -> dict[str, Any]:
        cur = self._load()
        if voice_copilot_allowlist is not None:
            try:
                cur["voice_copilot_allowlist"] = clean_voice_copilots(voice_copilot_allowlist)
            except ValueError as exc:
                return {"ok": False, "error": str(exc), **self.get_config()}
        if host_audio_camera is not None:
            cur["host_audio_camera"] = bool(host_audio_camera)
        if graph_presence_enabled is not None:
            cur["graph_presence_enabled"] = bool(graph_presence_enabled)
        if graph_token_env is not None:
            env_name = str(graph_token_env).strip()
            if env_name and not _ENV_VAR_RE.match(env_name):
                return {
                    "ok": False,
                    "error": (
                        "Microsoft Graph token must be an environment variable name, "
                        "not a secret value."
                    ),
                    **self.get_config(),
                }
            cur["graph_token_env"] = env_name or "OPENADAPT_GRAPH_ACCESS_TOKEN"
        if zoom_presence_enabled is not None:
            cur["zoom_presence_enabled"] = bool(zoom_presence_enabled)
        if zoom_token_env is not None:
            env_name = str(zoom_token_env).strip()
            if env_name and not _ENV_VAR_RE.match(env_name):
                return {
                    "ok": False,
                    "error": "Zoom token must be an environment variable name, not a secret value.",
                    **self.get_config(),
                }
            cur["zoom_token_env"] = env_name or "OPENADAPT_ZOOM_ACCESS_TOKEN"
        if visual_call_controls is not None:
            cur["visual_call_controls"] = bool(visual_call_controls)
        if pause_on_stale_required is not None:
            cur["pause_on_stale_required"] = bool(pause_on_stale_required)
        if clear_hold_s is not None:
            val = float(clear_hold_s)
            if val < 0.0 or val > 300.0:
                return {
                    "ok": False,
                    "error": "Clear-hold duration must be between 0 and 300 seconds.",
                    **self.get_config(),
                }
            cur["clear_hold_s"] = val
        _write_private_json(self._config_path, cur)
        return {"ok": True, **self.get_config()}

    def _host_signal(self, copilots: list[str], now: float) -> dict[str, Any]:
        """Check this computer's microphone and camera, minus approved voice apps."""

        signal: dict[str, Any] = {
            "adapter": "host_audio_camera",
            "active": False,
            "checked": False,
            "status": "ready",
            "observed_at": now,
            "error": None,
        }
        if sys.platform != "win32" and self._mic_provider is None:
            signal["status"] = "not_checked"
            signal["error"] = "Microphone and camera checks work only on Windows."
            return signal
        try:
            presence = flow_feature("runtime.call_presence")
            # A Flow without this name can check for calls but doesn't keep every
            # other signal pausing beside a listed app, so nothing is exempt.
            if not hasattr(presence, "VOICE_COPILOTS_ENV"):
                copilots = []
            adapter = presence.HostAudioCameraAdapter(
                mic_provider=self._mic_provider,
                camera_provider=self._camera_provider,
                exempt_processes=copilots,
            )
            seen = adapter.poll(now)
        except FlowFeatureUnavailable as exc:
            signal["status"] = "not_checked"
            signal["error"] = str(exc)
            return signal
        except (OSError, ValueError) as exc:
            signal["status"] = "error"
            signal["error"] = str(exc)
            return signal
        if seen.active:
            signal["active"] = True
            signal["checked"] = True
            signal["status"] = seen.reason
            return signal
        available = getattr(seen, "available", None)
        if available is None and self._mic_provider is None:
            # This Flow reports a refused read as an empty list.
            signal["status"] = "not_checked"
            signal["error"] = "This version can't tell whether Windows allowed the check."
            return signal
        if available is False:
            signal["status"] = "error"
            signal["error"] = seen.error
            return signal
        signal["checked"] = True
        if getattr(seen, "exempt_microphone_active", False):
            signal["status"] = "voice_app_listening"
        return signal

    def _presence_signal(
        self,
        *,
        provider: str,
        adapter: str,
        label: str,
        url: str,
        field: str,
        active_states: frozenset[str],
        cfg: dict[str, Any],
        now: float,
    ) -> dict[str, Any]:
        """Ask one presence service. Status only, and never the token."""

        signal: dict[str, Any] = {
            "adapter": adapter,
            "active": False,
            "checked": False,
            "status": "error",
            "observed_at": now,
            "error": None,
        }
        token, _ = self._resolve_token(provider, cfg)
        if not token:
            signal["status"] = "missing_token"
            signal["error"] = (
                f"No {label} token saved in Desktop vault or "
                f"environment variable {cfg[f'{provider}_token_env']}."
            )
            return signal
        try:
            data = self._http_get(
                url, {"Authorization": f"Bearer {token}", "Accept": "application/json"}, 4.0
            )
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            signal["error"] = _plain_error(exc)
            return signal
        state = str(data.get(field) or "").strip()
        if state.lower() in _UNKNOWN_PRESENCE:
            signal["status"] = "unknown"
            signal["error"] = f"{label} didn't say whether you're in a call."
            return signal
        signal.update(status=state, checked=True, active=state in active_states)
        return signal

    def remote_signals(self) -> list[dict[str, Any]]:
        """The presence services that are turned on. Each check is a web request."""

        cfg = self._load()
        now = time.time()
        signals: list[dict[str, Any]] = []
        if cfg["graph_presence_enabled"]:
            signals.append(
                self._presence_signal(
                    provider="graph",
                    adapter="microsoft_graph_presence",
                    label="Microsoft Graph",
                    url=self._graph_url,
                    field="activity",
                    active_states=_GRAPH_ACTIVE,
                    cfg=cfg,
                    now=now,
                )
            )
        if cfg["zoom_presence_enabled"]:
            signals.append(
                self._presence_signal(
                    provider="zoom",
                    adapter="zoom_presence",
                    label="Zoom",
                    url=self._zoom_url,
                    field="status",
                    active_states=_ZOOM_ACTIVE,
                    cfg=cfg,
                    now=now,
                )
            )
        return signals

    def pause_reasons(self, signals: Sequence[Mapping[str, Any]]) -> list[str]:
        """Why these signals pause, by the rule a run applies.

        A presence service that is turned on but can't be read pauses too,
        unless ``pause_on_stale_required`` is off.
        """

        stale_pauses = bool(self._load()["pause_on_stale_required"])
        reasons = []
        for signal in signals:
            if signal["active"]:
                reasons.append(f"{signal['adapter']}:{signal['status']}")
            elif (
                stale_pauses
                and not signal["checked"]
                and signal["adapter"] in {"microsoft_graph_presence", "zoom_presence"}
            ):
                reasons.append(f"{signal['adapter']}:stale_required")
        return reasons

    def test_signals(self) -> dict[str, Any]:
        """Check every enabled call signal, and say which ones couldn't be checked."""

        cfg = self._load()
        now = time.time()
        signals: list[dict[str, Any]] = []
        if cfg["host_audio_camera"]:
            signals.append(self._host_signal(cfg["voice_copilot_allowlist"], now))
        signals.extend(self.remote_signals())
        if cfg["visual_call_controls"]:
            # Neither this check nor a run reads the screen for a call.
            signals.append(
                {
                    "adapter": "local_visual_call_controls",
                    "active": False,
                    "checked": False,
                    "status": "not_supported",
                    "observed_at": now,
                    "error": _VISUAL_UNSUPPORTED,
                }
            )
        reasons = self.pause_reasons(signals)
        return {
            "ok": True,
            "paused": bool(reasons),
            "coverage": coverage_of(signals),
            "reasons": reasons,
            "signals": signals,
        }


def call_detection_handlers(dispatcher: Any) -> dict[str, Callable[..., dict[str, Any]]]:
    """IPC handlers for call-detection configuration and live status checks."""

    def _svc() -> CallDetectionService:
        svc = getattr(dispatcher, "_call_detection_service", None)
        if svc is None:
            svc = CallDetectionService(dispatcher.config.data_dir)
            dispatcher._call_detection_service = svc
        return svc

    def get_call_detection_config(**params: Any) -> dict[str, Any]:
        return _svc().get_config()

    def set_call_detection_config(**params: Any) -> dict[str, Any]:
        return _svc().set_config(
            host_audio_camera=params.get("host_audio_camera"),
            graph_presence_enabled=params.get("graph_presence_enabled"),
            graph_token_env=params.get("graph_token_env"),
            zoom_presence_enabled=params.get("zoom_presence_enabled"),
            zoom_token_env=params.get("zoom_token_env"),
            visual_call_controls=params.get("visual_call_controls"),
            pause_on_stale_required=params.get("pause_on_stale_required"),
            clear_hold_s=params.get("clear_hold_s"),
            voice_copilot_allowlist=params.get("voice_copilot_allowlist"),
        )

    def test_call_detection(**params: Any) -> dict[str, Any]:
        return _svc().test_signals()

    def set_presence_token(**params: Any) -> dict[str, Any]:
        return _svc().set_presence_token(
            provider=str(params.get("provider") or ""),
            token=str(params.get("token") or ""),
        )

    def clear_presence_token(**params: Any) -> dict[str, Any]:
        return _svc().clear_presence_token(provider=str(params.get("provider") or ""))

    return {
        "get_call_detection_config": get_call_detection_config,
        "set_call_detection_config": set_call_detection_config,
        "test_call_detection": test_call_detection,
        "set_presence_token": set_presence_token,
        "clear_presence_token": clear_presence_token,
    }
