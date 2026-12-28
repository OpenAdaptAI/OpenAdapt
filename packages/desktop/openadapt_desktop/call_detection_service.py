"""Desktop service for configuring and testing multi-signal enterprise call detection.

Stores non-secret signal preferences in ``<data_dir>/call_detection.json``
(mode 0600). OAuth bearer tokens for Microsoft Graph or Zoom presence are
referenced by environment variable name only (never written to disk).
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

from openadapt_desktop.private_fs import ensure_private_dir, make_private_file

_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
GRAPH_PRESENCE_URL = "https://graph.microsoft.com/v1.0/me/presence"
ZOOM_PRESENCE_URL = "https://api.zoom.us/v2/users/me/presence_status"

_GRAPH_ACTIVE = frozenset({"InACall", "InAConferenceCall", "InAMeeting", "Presenting"})
_ZOOM_ACTIVE = frozenset({"In_A_Meeting", "On_A_Phone_Call", "Presenting", "Sharing_Screen"})

HttpGetFn = Callable[[str, Mapping[str, str], float], dict[str, Any]]


def _default_http_get(url: str, headers: Mapping[str, str], timeout_s: float) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=dict(headers), method="GET")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return dict(json.loads(resp.read().decode("utf-8")))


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
    ) -> None:
        self.data_dir = Path(data_dir)
        self._config_path = self.data_dir / "call_detection.json"
        self._http_get: HttpGetFn = http_get or _default_http_get
        self._graph_url = graph_url
        self._zoom_url = zoom_url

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
        return out

    def get_config(self) -> dict[str, Any]:
        cfg = self._load()
        return {
            **cfg,
            "graph_token_present": bool(os.environ.get(str(cfg["graph_token_env"]), "").strip()),
            "zoom_token_present": bool(os.environ.get(str(cfg["zoom_token_env"]), "").strip()),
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
    ) -> dict[str, Any]:
        cur = self._load()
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

    def test_signals(self) -> dict[str, Any]:
        """Poll all enabled call-detection signals and return status + timestamp only."""
        cfg = self._load()
        now = time.time()
        signals: list[dict[str, Any]] = []
        reasons: list[str] = []

        if cfg["host_audio_camera"]:
            signals.append(
                {
                    "adapter": "host_audio_camera",
                    "active": False,
                    "status": "ready",
                    "observed_at": now,
                    "error": None,
                }
            )

        if cfg["graph_presence_enabled"]:
            tok = os.environ.get(str(cfg["graph_token_env"]), "").strip()
            if not tok:
                signals.append(
                    {
                        "adapter": "microsoft_graph_presence",
                        "active": False,
                        "status": "missing_token",
                        "observed_at": now,
                        "error": f"Environment variable {cfg['graph_token_env']} is not set.",
                    }
                )
            else:
                try:
                    data = self._http_get(
                        self._graph_url,
                        {"Authorization": f"Bearer {tok}", "Accept": "application/json"},
                        4.0,
                    )
                    activity = str(data.get("activity") or "unknown")
                    active = activity in _GRAPH_ACTIVE
                    if active:
                        reasons.append(f"microsoft_graph_presence:{activity}")
                    signals.append(
                        {
                            "adapter": "microsoft_graph_presence",
                            "active": active,
                            "status": activity,
                            "observed_at": now,
                            "error": None,
                        }
                    )
                except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                    signals.append(
                        {
                            "adapter": "microsoft_graph_presence",
                            "active": False,
                            "status": "error",
                            "observed_at": now,
                            "error": str(exc),
                        }
                    )

        if cfg["zoom_presence_enabled"]:
            tok = os.environ.get(str(cfg["zoom_token_env"]), "").strip()
            if not tok:
                signals.append(
                    {
                        "adapter": "zoom_presence",
                        "active": False,
                        "status": "missing_token",
                        "observed_at": now,
                        "error": f"Environment variable {cfg['zoom_token_env']} is not set.",
                    }
                )
            else:
                try:
                    data = self._http_get(
                        self._zoom_url,
                        {"Authorization": f"Bearer {tok}", "Accept": "application/json"},
                        4.0,
                    )
                    status = str(data.get("status") or "unknown")
                    active = status in _ZOOM_ACTIVE
                    if active:
                        reasons.append(f"zoom_presence:{status}")
                    signals.append(
                        {
                            "adapter": "zoom_presence",
                            "active": active,
                            "status": status,
                            "observed_at": now,
                            "error": None,
                        }
                    )
                except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                    signals.append(
                        {
                            "adapter": "zoom_presence",
                            "active": False,
                            "status": "error",
                            "observed_at": now,
                            "error": str(exc),
                        }
                    )

        if cfg["visual_call_controls"]:
            signals.append(
                {
                    "adapter": "local_visual_call_controls",
                    "active": False,
                    "status": "ready",
                    "observed_at": now,
                    "error": None,
                }
            )

        return {
            "ok": True,
            "paused": bool(reasons),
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
        )

    def test_call_detection(**params: Any) -> dict[str, Any]:
        return _svc().test_signals()

    return {
        "get_call_detection_config": get_call_detection_config,
        "set_call_detection_config": set_call_detection_config,
        "test_call_detection": test_call_detection,
    }
