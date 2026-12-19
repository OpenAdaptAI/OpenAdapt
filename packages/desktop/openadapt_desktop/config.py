"""Engine configuration using pydantic-settings.

Settings are loaded from environment variables (prefixed with OPENADAPT_)
and validated at startup. The build profile (enterprise, community, full)
determines which storage backends are available.

Configuration validation chain (from design doc Section 7.6):
    1. Build includes backend? -> Hard error if mismatch.
    2. Credentials valid? -> Verify S3 bucket access, HF token, etc.
    3. Log the active configuration to audit.jsonl.

See design doc Section 7.6 for the full .env specification.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

from openadapt_desktop._regulated_policy import LOCKS, is_regulated_mode

# Non-secret on-disk config lives here (spec section 3e). Secrets (ingest token,
# Supabase refresh token) NEVER land in this file -- they go to the OS keychain
# via ``openadapt_desktop.auth.store``. Overridable for tests via OPENADAPT_CONFIG_TOML.
DEFAULT_CONFIG_TOML = Path.home() / ".openadapt" / "config.toml"

# Maps ``[hosted]`` TOML keys onto EngineConfig field names. Keys not listed
# here are ignored, so a file that still carries the retired ``phi_mode`` key
# (a Settings switch nothing ever read, removed in 0.35.3) keeps loading.
_HOSTED_KEY_MAP = {
    "host": "hosted_host",
    "deployment_lane": "deployment_lane",
    "poll_interval_s": "poll_interval_s",
    "runner_enabled": "runner_enabled",
    "allow_local_pairing": "allow_local_pairing",
    "paired_workspace_id": "paired_workspace_id",
    "paired_workspace_name": "paired_workspace_name",
}


def _config_toml_path() -> Path:
    override = os.environ.get("OPENADAPT_CONFIG_TOML", "").strip()
    return Path(override) if override else DEFAULT_CONFIG_TOML


class HostedTomlSource(PydanticBaseSettingsSource):
    """Loads non-secret hosted config from ``~/.openadapt/config.toml``.

    Reads the ``[hosted]`` table (plus any top-level keys matching fields) and
    contributes them at LOWER priority than env/init, so environment variables
    always win. Secrets are ignored here by construction -- they are not written
    to the file.
    """

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        path = _config_toml_path()
        if not path.exists():
            return {}
        try:
            data = tomllib.loads(path.read_text())
        except (tomllib.TOMLDecodeError, OSError):
            return {}

        values: dict[str, Any] = {}
        hosted = data.get("hosted", {})
        if isinstance(hosted, dict):
            for toml_key, field_name in _HOSTED_KEY_MAP.items():
                if toml_key in hosted:
                    values[field_name] = hosted[toml_key]
        # Allow flat top-level overrides for non-hosted fields too.
        for key, value in data.items():
            if key != "hosted" and key in self.settings_cls.model_fields:
                values.setdefault(key, value)
        return values


class EngineConfig(BaseSettings):
    """Configuration for the OpenAdapt Desktop engine.

    All settings can be overridden via environment variables with the
    OPENADAPT_ prefix (e.g., OPENADAPT_STORAGE_MODE=enterprise). Non-secret
    hosted settings may also be set in ``~/.openadapt/config.toml`` under a
    ``[hosted]`` table; environment variables take precedence over the file.
    """

    model_config = {
        "env_prefix": "OPENADAPT_",
        "validate_assignment": True,
        "hide_input_in_errors": True,
    }

    @model_validator(mode="before")
    @classmethod
    def _local_defaults(cls, values: dict[str, Any]) -> dict[str, Any]:
        if is_regulated_mode(()):
            values = {**values, "deployment_lane": "byoc", "runner_enabled": False}
        return values

    @field_validator(
        "storage_mode",
        "s3_bucket",
        "s3_endpoint",
        "s3_access_key_id",
        "s3_secret_access_key",
        "runner_enabled",
        "deployment_lane",
    )
    @classmethod
    def _require_local(cls, value: Any, info: Any) -> Any:
        if is_regulated_mode(()) and value != {
            "storage_mode": "air-gapped",
            "deployment_lane": "byoc",
            "runner_enabled": False,
        }.get(info.field_name, ""):
            raise ValueError(
                "Regulated mode requires air-gapped storage, BYOC and a disabled runner. "
                "Remove cloud and S3 settings."
            )
        return value

    def model_post_init(self, context: Any, /) -> None:
        # Check explicit storage settings before locking the process environment.
        super().model_post_init(context)
        if is_regulated_mode(()):
            os.environ.update(LOCKS)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Priority: init > env > dotenv > config.toml > file secrets.
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            HostedTomlSource(settings_cls),
            file_secret_settings,
        )

    # --- General ---
    data_dir: Path = Field(
        default=Path.home() / ".openadapt",
        description="Root directory for all OpenAdapt data (captures, archives, databases).",
    )
    log_level: str = Field(
        default="INFO",
        description="Logging level (DEBUG, INFO, WARNING, ERROR).",
    )

    # --- Storage ---
    storage_mode: str = Field(
        default="air-gapped",
        description=(
            "Storage mode: air-gapped (local only), enterprise (S3), "
            "community (HF Hub + R2), full (all backends)."
        ),
    )
    max_storage_gb: float = Field(
        default=50.0,
        description="Maximum disk usage in GB before automatic cleanup.",
    )
    retention_days: int = Field(
        default=30,
        description="How many days to retain captures before deletion.",
    )
    archive_after_hours: int = Field(
        default=24,
        description="Compress hot-tier captures after this many hours.",
    )

    # --- Recording ---
    recording_quality: str = Field(
        default="standard",
        description="Recording quality preset: low, standard, high, lossless.",
    )
    idle_fps: float = Field(
        default=0.1,
        description="Frame rate when user is idle (frames per second).",
    )
    active_fps: float = Field(
        default=10.0,
        description="Frame rate when user is active (frames per second).",
    )
    burst_fps: float = Field(
        default=30.0,
        description="Frame rate during burst capture (frames per second).",
    )

    # --- Upload ---
    upload_require_review: bool = Field(
        default=True,
        description="Require user review before any upload.",
    )
    upload_bandwidth_limit_mbps: float = Field(
        default=5.0,
        description="Maximum upload bandwidth in MB/s.",
    )
    upload_schedule: str = Field(
        default="idle",
        description="Upload schedule: idle, always, manual, or cron expression.",
    )

    # --- S3 (enterprise) ---
    s3_bucket: str = Field(default="", description="S3 bucket name.")
    s3_region: str = Field(default="us-east-1", description="AWS region for S3.")
    s3_access_key_id: str = Field(default="", description="AWS access key ID.")
    s3_secret_access_key: str = Field(default="", description="AWS secret access key.")
    s3_endpoint: str = Field(
        default="",
        description="Custom S3 endpoint (for MinIO, R2).",
    )

    # --- Hosted control plane (app.openadapt.ai) ---
    hosted_host: str = Field(
        default="https://app.openadapt.ai",
        description="Base URL of the hosted control plane (ingest, needs-attention).",
    )
    deployment_lane: str = Field(
        default="cloud",
        description=(
            "Lane routing the PHI boundary: 'cloud' (non-PHI, push recordings to "
            "the server to compile) or 'byoc' (regulated -- recordings + teach "
            "stay local; only PHI-free descriptors sync up)."
        ),
    )
    poll_interval_s: int = Field(
        default=60,
        description="Seconds between needs-attention count polls (never < 30).",
    )
    allow_local_pairing: bool = Field(
        default=False,
        description=(
            "Developer setting: accept openadapt://connect links that name a "
            "Cloud server on this computer (localhost). Off by default, so a "
            "connect link can only name app.openadapt.ai. Set it with "
            "OPENADAPT_ALLOW_LOCAL_PAIRING or allow_local_pairing in the "
            "[hosted] table of config.toml; a link or the window can't turn it on."
        ),
    )
    paired_workspace_id: str = Field(
        default="",
        description=(
            "Cloud workspace id this computer switched to from a connect link. "
            "Display only; Cloud decides what the credential can reach."
        ),
    )
    paired_workspace_name: str = Field(
        default="",
        description="Cloud workspace name shown with paired_workspace_id.",
    )
    runner_enabled: bool = Field(
        default=False,
        description=("Enable the outbound hosted runner for admitted dispatches. Off by default."),
    )

    # --- Mobile attended-decision portal (openadapt_desktop/portal) ---
    # The portal is loopback-only by default. Publishing it to a phone requires
    # BOTH an explicit ingress mode and an explicit acknowledgement, and any
    # incomplete combination fails closed rather than widening the bind address.
    portal_ingress_mode: str = Field(
        default="loopback",
        description=(
            "Where the decision portal is published: 'loopback' (default -- this "
            "computer only) or 'customer_ingress' (your organization's HTTPS/VPN "
            "hostname forwards to it)."
        ),
    )
    portal_public_origin: str = Field(
        default="",
        description=(
            "The exact https origin your reverse proxy or VPN publishes for this "
            "runner, e.g. https://openadapt.runner.example. Required for "
            "'customer_ingress'; must not be set for 'loopback'."
        ),
    )
    portal_bind_host: str = Field(
        default="",
        description=(
            "Optional literal IP address the portal binds when your ingress is "
            "not on this host. Wildcard addresses are always refused; leave "
            "empty to keep the portal on 127.0.0.1 behind a same-host proxy."
        ),
    )
    portal_ingress_acknowledged: bool = Field(
        default=False,
        description=(
            "Explicit record that your organization operates the trusted "
            "HTTPS/VPN ingress in front of this runner and has reviewed showing "
            "protected evidence on phones. Required for 'customer_ingress'."
        ),
    )
    portal_port: int = Field(
        default=0,
        description="Portal TCP port; 0 selects an ephemeral loopback port.",
    )
    portal_console_port: int = Field(
        default=7863,
        description="Loopback port for the supervised openadapt-flow attended console.",
    )

    # --- Audit ---
    network_audit_log: bool = Field(
        default=True,
        description="Log all outbound network requests to audit.jsonl.",
    )
    audit_log_path: Path = Field(
        default=Path.home() / ".openadapt" / "audit.jsonl",
        description="Path to the network audit log file.",
    )
