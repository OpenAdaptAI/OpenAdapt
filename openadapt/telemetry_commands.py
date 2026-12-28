"""``openadapt telemetry``: see what usage stats send, and turn them off or on.

These commands report nothing about themselves (``_cli_telemetry`` skips them),
so ``openadapt telemetry off`` never sends an event on its way out.
"""

from __future__ import annotations

import json

import click

from openadapt import telemetry as core

#: Why a rule decided, in words. The key is ``telemetry_status().source``.
_REASONS = {
    "mdm_policy": "this computer's policy file, which your IT team manages",
    "workstation_mode": "OPENADAPT_WORKSTATION_MODE names a managed runner",
    "pyproject.toml": "the nearest pyproject.toml, under [tool.openadapt]",
    "config.toml": "your settings file",
    "telemetry.json": "the settings file of the openadapt-telemetry package",
    "ci": "this is a CI machine",
    "default": "nothing turns it off",
    "error": "the settings couldn't be read",
}


def _reason(source: str) -> str:
    if source.startswith("env:"):
        return f"the environment variable {source[4:]}"
    return _REASONS.get(source, source)


def _path(source: str) -> str:
    paths = {
        "mdm_policy": core.policy_path,
        "config.toml": core.config_path,
        "telemetry.json": core.legacy_config_path,
    }
    return f" ({paths[source]()})" if source in paths else ""


@click.group("telemetry")
def telemetry() -> None:
    """See, inspect, or turn off anonymous usage stats."""


@telemetry.command("status")
def status() -> None:
    """Show whether usage stats are on, and what decided it."""
    enabled, source = core.telemetry_status()
    endpoint = core.endpoint()
    address = f"{endpoint[1]}/capture/" if endpoint else "none (not a valid address)"
    click.echo(f"Usage stats: {'on' if enabled else 'off'}")
    click.echo(f"Source:      {source}: {_reason(source)}{_path(source)}")
    click.echo(f"Install ID:  {core.stored_install_id() or 'none'}")
    click.echo(f"Settings:    {core.config_path()}")
    click.echo(f"Endpoint:    {address}")
    click.echo("")
    click.echo("See what was sent:  openadapt telemetry inspect")
    click.echo("Turn off:           openadapt telemetry off")
    click.echo("Turn on:            openadapt telemetry on")
    click.echo("Details:            https://openadapt.ai/telemetry")


def _save(enabled: bool) -> None:
    try:
        core.set_telemetry_enabled(enabled)
    except (OSError, ValueError) as exc:
        value = "share" if enabled else "off"
        raise click.ClickException(
            f"The choice wasn't fully saved: {exc}\n"
            f'Set usage_stats = "{value}" under [privacy] in {core.config_path()}'
            + ("." if enabled else ", or set DO_NOT_TRACK=1.")
        ) from exc


@telemetry.command("off")
def off() -> None:
    """Stop usage stats and delete this computer's install ID."""
    _save(False)
    enabled, source = core.telemetry_status()
    if enabled:
        raise click.ClickException(
            f"Your choice is saved, but usage stats are still on because of "
            f"{_reason(source)}. Unset it, or set DO_NOT_TRACK=1."
        )
    click.echo("Usage stats are off. The install ID on this computer is deleted.")
    click.echo(f"Saved in {core.config_path()}")


@telemetry.command("on")
def on() -> None:
    """Turn usage stats on."""
    _save(True)
    enabled, source = core.telemetry_status()
    click.echo(f"Saved in {core.config_path()}")
    if enabled:
        click.echo("Usage stats are on.")
    else:
        click.echo(
            f"Warning: usage stats are still off because of {_reason(source)}"
            f"{_path(source)}.",
            err=True,
        )


@telemetry.command("inspect")
@click.option(
    "--limit",
    type=click.IntRange(1, core.RECENT_LIMIT),
    default=10,
    show_default=True,
    help="How many of the latest requests to show.",
)
@click.option("--json", "as_json", is_flag=True, help="Print one JSON array.")
def inspect(limit: int, as_json: bool) -> None:
    """Show the latest requests, exactly as sent, without the project key."""
    events = core.recent_events(limit)
    if as_json:
        click.echo(json.dumps(events, indent=2))
        return
    if not events:
        click.echo("No usage stats have been sent from this computer.")
        return
    for event in events:
        click.echo(json.dumps(event, indent=2))
    click.echo(
        f"\n{len(events)} most recent, oldest first. This computer keeps the last "
        f"{core.RECENT_LIMIT}.",
        err=True,
    )
