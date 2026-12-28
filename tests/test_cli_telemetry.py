"""What one ``openadapt`` command reports, and what it never does."""

from __future__ import annotations

import json
import sys

import click
import pytest
from click.testing import CliRunner

from openadapt import _cli_telemetry, cli, telemetry

SECRET = "/Users/jane.roe/patients.csv"


def _walk(command: click.Command, path: tuple[str, ...] = ()):
    yield path, command
    if isinstance(command, click.Group):
        for name, child in command.commands.items():
            yield from _walk(child, (*path, name))


def test_every_command_and_option_is_in_the_lists() -> None:
    """A name missing here would be reported as ``other`` or left out."""
    names, flags = set(), set()
    for path, command in _walk(cli.main):
        names |= set(path)
        for option in command.params:
            if isinstance(option, click.Option):
                spelled = (*option.opts, *option.secondary_opts)
                flags |= {o[2:] for o in spelled if o.startswith("--")}
    assert names - telemetry.PROPERTIES["command"] == set()
    assert flags - telemetry._FLAG_NAMES == set()


@pytest.fixture
def probe():
    """A command that ends however the test asks."""
    ending: list = [None]

    @click.command("doctor", context_settings={"ignore_unknown_options": True})
    @click.argument("args", nargs=-1, type=click.UNPROCESSED)
    def doctor(args) -> None:
        if ending[0] is not None:
            raise ending[0]

    original = cli.main.commands["doctor"]
    cli.main.commands["doctor"] = doctor
    yield ending
    cli.main.commands["doctor"] = original


def _run(*args: str):
    return CliRunner().invoke(cli.main, list(args))


def test_a_finished_command(usage, probe) -> None:
    usage.share()
    assert _run("doctor", SECRET, "--json", f"--out={SECRET}").exit_code == 0
    assert usage.names() == ["cli_command_invoked", "cli_command_completed"]
    done = usage.props("cli_command_completed")
    assert done["command"] == "doctor"
    assert done["subcommand"] == "none"
    assert done["flags"] == ["json", "out"]
    assert done["exit_code"] == 0
    assert done["duration_ms"] >= 0
    assert done["surface"] == "cli"
    assert {"is_first_run", "days_since_install"} <= set(done)
    assert "jane" not in json.dumps(usage.sent)


@pytest.mark.parametrize(
    ("ending", "code", "error"),
    [
        (SystemExit(3), 3, "SystemExit"),
        (SystemExit(f"could not read {SECRET}"), 1, "SystemExit"),
        (click.ClickException(SECRET), 1, "ClickException"),
        (click.UsageError(SECRET), 2, "UsageError"),
        (FileNotFoundError(SECRET), 1, "FileNotFoundError"),
    ],
)
def test_a_failed_command_reports_the_class_not_the_message(
    usage, probe, ending, code, error
) -> None:
    usage.share()
    probe[0] = ending
    _run("doctor", SECRET, "--token", "oai_ingest_secret")
    assert usage.names() == ["cli_command_invoked", "cli_command_failed"]
    failed = usage.props("cli_command_failed")
    assert (failed["exit_code"], failed["error_class"]) == (code, error)
    assert "jane" not in json.dumps(usage.sent)
    assert "oai_ingest" not in json.dumps(usage.sent)


def test_an_explicit_clean_exit_is_a_completion(usage, probe) -> None:
    usage.share()
    probe[0] = SystemExit(0)
    _run("doctor")
    assert usage.names()[-1] == "cli_command_completed"


def test_a_mistyped_command_is_not_repeated(usage) -> None:
    usage.share()
    assert _run("jane-roe-chart", SECRET).exit_code == 2
    failed = usage.props("cli_command_failed")
    assert failed["command"] in {"none", "other"}
    assert "jane" not in json.dumps(usage.sent)


def test_values_after_an_option_and_a_double_dash_are_ignored(usage) -> None:
    usage.share()
    group = cli.main.commands["doctor"]
    names = _cli_telemetry._names(
        group, ["doctor", "--name", "jane", "--", "--json", "--jane-roe"]
    )
    assert telemetry.sanitize(names) == {
        "command": "doctor",
        "subcommand": "none",
        "flags": ["name"],
    }


def test_nothing_is_sent_without_consent(usage, probe, monkeypatch) -> None:
    assert _run("doctor", SECRET).exit_code == 0
    usage.share()
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    assert _run("doctor", SECRET).exit_code == 0
    assert usage.sent == []


def test_a_broken_sender_never_changes_the_command(usage, probe, monkeypatch) -> None:
    usage.share()

    def broken(*_args, **_kwargs):
        raise RuntimeError("telemetry is broken")

    monkeypatch.setattr(_cli_telemetry.client, "capture", broken)
    assert _run("doctor", SECRET).exit_code == 0


def test_output_is_the_same_with_and_without_sharing(usage) -> None:
    before = _run("version")
    usage.share()
    after = _run("version")
    assert (before.output, before.exit_code) == (after.output, after.exit_code)
    assert "openadapt.telemetry" in sys.modules
