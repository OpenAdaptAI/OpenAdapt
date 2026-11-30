"""``wrap --person`` signs the teach authorization in the same terminal session."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openadapt_flow import teach_authorization as ta
from openadapt_flow.jit.authority import KEY_PASSPHRASE_ENV
from openadapt_flow.wrap.person_authorization import (
    APPROVER_KEY_DIR,
    PersonAuthorizationError,
    approver_id_for,
    person_teach_authority,
)

ENV = {KEY_PASSPHRASE_ENV: "test-only-passphrase"}


class _Cache:
    def __init__(self) -> None:
        self.common: dict[str, Any] = {
            "url": "https://notes.example.test/app",
            "expect": {"list": "demo"},
            "on_screen": ["Notes"],
        }

    def task_id(self, prompt: str, params: dict[str, Any]) -> str:
        return "skill-0123456789abcdef"


def _setup() -> SimpleNamespace:
    return SimpleNamespace(
        cache=_Cache(),
        instruction="Add a note with the text {note}",
        parameters=("note",),
    )


def _answers(*replies: str):
    queue = list(replies)
    asked: list[str] = []

    def answer(prompt: str) -> str:
        asked.append(prompt)
        return queue.pop(0)

    answer.asked = asked  # type: ignore[attr-defined]
    return answer


def _sign(tmp_path: Path, *replies: str, person: str = "Pat Example") -> Any:
    return person_teach_authority(
        _setup(),
        {"note": "hello"},
        person=person,
        key_dir=tmp_path / "keys",
        input_fn=_answers(*replies),
        out=lambda line: None,
        env=ENV,
    )


def test_approver_id_from_a_name() -> None:
    assert approver_id_for("Richard Abrich") == "richard.abrich"
    assert approver_id_for("  Jane  O'Neil ") == "jane.o.neil"
    with pytest.raises(PersonAuthorizationError):
        approver_id_for("   ")


def test_fresh_key_dir_starts_the_roster_and_signs(tmp_path: Path) -> None:
    authority = _sign(tmp_path, "yes", "yes")
    key_dir = tmp_path / "keys"
    assert (key_dir / APPROVER_KEY_DIR / "pat.example.pem").is_file()
    assert authority.approver_root
    result = ta.verify(
        authority.statement, key_dir=key_dir, root=authority.approver_root
    )
    assert result.ok, result.detail
    st = result.statement
    assert st.authorizer == "pat.example"
    assert st.task.task_id == "skill-0123456789abcdef"
    assert st.task.summary == "Add a note with the text hello"
    assert st.purposes == ["teach"]
    assert st.origins == ["https://notes.example.test"]
    assert st.inputs["note"].value == "hello"
    assert st.writes.identity["list"].value == "demo"
    # The same check admission runs: the authority verifies for its task.
    assert authority.verify(purpose="teach", task_id="skill-0123456789abcdef").ok


def test_declining_the_roster_signs_nothing(tmp_path: Path) -> None:
    with pytest.raises(PersonAuthorizationError) as exc:
        _sign(tmp_path, "no")
    assert exc.value.code == "teach_auth_declined"
    assert not (tmp_path / "keys" / APPROVER_KEY_DIR).exists()


def test_declining_the_statement_signs_nothing(tmp_path: Path) -> None:
    with pytest.raises(PersonAuthorizationError) as exc:
        _sign(tmp_path, "yes", "no")
    assert exc.value.code == "teach_auth_declined"
    assert not list((tmp_path / "keys").rglob(ta.SIGNATURE_FILE))


def test_a_second_run_reuses_the_persons_key(tmp_path: Path) -> None:
    first = _sign(tmp_path, "yes", "yes")
    # The roster exists now, so only the statement prompt is asked.
    second = _sign(tmp_path, "yes")
    assert second.approver_root == first.approver_root
    assert second.statement != first.statement
    assert ta.verify(
        second.statement, key_dir=tmp_path / "keys", root=second.approver_root
    ).ok


def test_someone_elses_roster_is_never_joined(tmp_path: Path) -> None:
    _sign(tmp_path, "yes", "yes", person="Pat Example")
    with pytest.raises(PersonAuthorizationError) as exc:
        _sign(tmp_path, "yes", person="Sam Other")
    assert exc.value.code == "teach_auth_unknown_signer"
    assert "jit approver add --principal sam.other" in exc.value.message
    assert not (tmp_path / "keys" / APPROVER_KEY_DIR / "sam.other.pem").exists()


class _Stop(Exception):
    pass


def _cli_args(monkeypatch: pytest.MonkeyPatch, setup: Any, signer: Any) -> Any:
    from openadapt_flow.integrations.agents import providers, recording
    from openadapt_flow.wrap import cli
    from openadapt_flow.wrap import person_authorization as pa

    monkeypatch.setattr(recording, "load_task", lambda *_a, **_k: setup)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.sys.stderr, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(pa, "person_teach_authority", signer)

    def build(*_a: Any, **_k: Any) -> Any:
        raise _Stop

    monkeypatch.setattr(providers, "build_agent", build)
    parser = cli.build_parser()
    args = parser.parse_args(
        [
            "--task",
            "task.json",
            "--person",
            "Pat Example",
            "--max-cost-usd",
            "2",
            "--param",
            "note=hello",
        ]
    )
    return cli, parser, args


def test_wrap_person_signs_before_the_agent_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = _setup()
    setup.cache.server = lambda *_: None  # type: ignore[attr-defined]
    calls: list[dict[str, Any]] = []
    authority = object()

    def signer(task: Any, values: dict[str, str], **kwargs: Any) -> Any:
        calls.append({"values": values, **kwargs})
        return authority

    cli, parser, args = _cli_args(monkeypatch, setup, signer)
    with pytest.raises(_Stop):
        cli._task(args, parser)
    assert len(calls) == 1
    assert calls[0]["values"] == {"note": "hello"}
    assert calls[0]["person"] == "Pat Example"
    assert setup.cache.common["teach_authorization"] is authority


def test_wrap_person_refusal_stops_before_the_agent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = _setup()
    setup.cache.server = lambda *_: None  # type: ignore[attr-defined]

    def signer(*_a: Any, **_k: Any) -> Any:
        raise PersonAuthorizationError("teach_auth_declined", "not signed")

    cli, parser, args = _cli_args(monkeypatch, setup, signer)
    with pytest.raises(SystemExit) as exc:
        cli._task(args, parser)
    assert exc.value.code == 2
    assert "teach_auth_declined" in capsys.readouterr().err
    assert "teach_authorization" not in setup.cache.common


def test_wrap_person_with_a_given_authorization_signs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = _setup()
    setup.cache.server = lambda *_: None  # type: ignore[attr-defined]
    given = object()
    setup.cache.common["teach_authorization"] = given

    def signer(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("must not ask to sign")

    cli, parser, args = _cli_args(monkeypatch, setup, signer)
    with pytest.raises(_Stop):
        cli._task(args, parser)
    assert setup.cache.common["teach_authorization"] is given
