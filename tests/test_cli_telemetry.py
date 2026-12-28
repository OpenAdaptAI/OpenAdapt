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


def test_every_generic_command_and_option_is_in_the_lists() -> None:
    """A benchmark target never belongs in the shared telemetry vocabulary."""
    names, flags = set(), set()
    for path, command in _walk(cli.main):
        names |= set(path)
        for option in command.params:
            if isinstance(option, click.Option):
                spelled = (*option.opts, *option.secondary_opts)
                flags |= {o[2:] for o in spelled if o.startswith("--")}
    assert names - telemetry.PROPERTIES["command"] == {"medplum"}
    assert flags - telemetry._FLAG_NAMES == set()
    assert telemetry.sanitize(
        {"subcommand": "medplum", "flags": ["--seed-mockmed"]}
    ) == {"subcommand": "other", "flags": []}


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


def test_nothing_is_sent_after_an_opt_out(usage, probe, monkeypatch) -> None:
    usage.refuse()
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
    usage.refuse()
    before = _run("version")
    usage.share()
    after = _run("version")
    assert (before.output, before.exit_code) == (after.output, after.exit_code)
    assert "openadapt.telemetry" in sys.modules


# ------------------------------------------------------------ the first-run notice


@pytest.fixture
def shown(monkeypatch):
    """The ``quiet`` value of every call for the notice."""
    seen: list[bool] = []
    monkeypatch.setattr(
        telemetry,
        "maybe_print_first_run_notice",
        lambda quiet=False: seen.append(quiet),
    )
    return seen


def test_the_notice_comes_before_the_first_event(usage, probe, monkeypatch) -> None:
    sent_by_then = []
    monkeypatch.setattr(
        telemetry,
        "maybe_print_first_run_notice",
        lambda quiet=False: sent_by_then.append((quiet, len(usage.sent))),
    )
    _run("doctor")
    assert sent_by_then == [(False, 0)]
    assert usage.names()[0] == "cli_command_invoked"


@pytest.mark.parametrize("option", ["--json", "--quiet"])
def test_a_quiet_command_shows_no_notice(usage, probe, shown, option) -> None:
    _run("doctor", option)
    assert shown == [True]


def test_shell_completion_reports_nothing(usage, shown, monkeypatch) -> None:
    monkeypatch.setenv("_OPENADAPT_COMPLETE", "zsh_complete")
    with _cli_telemetry.invocation([]):
        assert _cli_telemetry._current is None
    assert (shown, usage.sent) == ([], [])


# ------------------------------------------------------------ openadapt telemetry


def _written(usage) -> set[str]:
    return {path.name for path in usage.config.parent.iterdir()}


def test_off_as_the_first_command_sends_and_keeps_nothing(usage, shown) -> None:
    result = _run("telemetry", "off")
    assert result.exit_code == 0, result.output
    assert (shown, usage.sent) == ([], [])
    assert _written(usage) == {"config.toml"}
    assert telemetry.telemetry_status() == (False, "config.toml")


def test_status_names_the_rule_and_makes_no_id(usage, monkeypatch) -> None:
    result = _run("telemetry", "status")
    assert "Usage stats: on" in result.output
    assert "default" in result.output
    assert "Install ID:  none" in result.output
    assert str(usage.config) in result.output
    assert "https://app.openadapt.ai/api/telemetry/ingest" in result.output
    assert _written(usage) == set()

    made = telemetry.install_id()
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    result = _run("telemetry", "status")
    assert "Usage stats: off" in result.output
    assert "env:DO_NOT_TRACK" in result.output
    assert made in result.output


def test_off_then_on(usage) -> None:
    telemetry.install_id()
    assert _run("telemetry", "off").exit_code == 0
    assert "telemetry_id" not in _written(usage)
    result = _run("telemetry", "on")
    assert "Usage stats are on." in result.output
    assert 'usage_stats = "share"' in usage.config.read_text()


def test_on_says_what_still_turns_it_off(usage, monkeypatch) -> None:
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    result = _run("telemetry", "on")
    assert result.exit_code == 0
    assert "Usage stats are on." not in result.output
    assert "DO_NOT_TRACK" in result.stderr


def test_status_names_the_policy_file_that_decides(
    usage, monkeypatch, tmp_path
) -> None:
    extra = tmp_path / "extra.toml"
    extra.write_text('[privacy]\nusage_stats = "off"\n')
    monkeypatch.setenv("OPENADAPT_POLICY_TOML", str(extra))
    assert str(extra) in _run("telemetry", "status").output


def test_off_says_so_when_a_variable_keeps_it_on(usage, monkeypatch) -> None:
    monkeypatch.setenv("OPENADAPT_TELEMETRY", "1")
    result = _run("telemetry", "off")
    assert result.exit_code == 1
    assert "still on because of the environment variable OPENADAPT_TELEMETRY" in (
        result.output
    )


def test_a_choice_that_cannot_be_saved_is_an_error(usage) -> None:
    usage.config.write_text("not toml [")
    result = _run("telemetry", "off")
    assert result.exit_code == 1
    assert "DO_NOT_TRACK=1" in result.output


def test_inspect_shows_what_was_sent(usage, probe) -> None:
    assert "no kept requests" in _run("telemetry", "inspect").output
    _run("doctor", SECRET)
    expected = usage.sent
    assert json.loads(_run("telemetry", "inspect", "--json").output) == expected
    last = _run("telemetry", "inspect", "--limit", "1").stdout
    assert json.loads(last) == expected[-1]
    assert telemetry.POSTHOG_PROJECT_KEY not in last
    assert len(usage.sent) == 2, "inspecting reports nothing"
