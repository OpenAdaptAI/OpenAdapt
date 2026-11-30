"""``wrap --person`` signs the teach authorization in the same terminal session."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openadapt_flow import teach_authorization as ta
from openadapt_flow.approval_mode import approver_roster as roster
from openadapt_flow.jit import authority
from openadapt_flow.jit.authority import KEY_PASSPHRASE_ENV
from openadapt_flow.wrap.person_authorization import (
    APPROVER_KEY_DIR,
    PersonAuthorizationError,
    approver_id_for,
    person_teach_authority,
)

ENV = {KEY_PASSPHRASE_ENV: "test-only-passphrase"}


class _Cache:
    def __init__(self, **common: Any) -> None:
        self.common: dict[str, Any] = {
            "url": "https://notes.example.test/app",
            "expect": {"list": "demo"},
            "on_screen": ["Notes"],
            **common,
        }

    def task_id(self, prompt: str, params: dict[str, Any]) -> str:
        return "skill-0123456789abcdef"


def _setup(**common: Any) -> SimpleNamespace:
    return SimpleNamespace(
        cache=_Cache(**common),
        instruction="Add a note with the text {note}",
        parameters=("note",),
    )


def _answers(*replies: str):
    queue = list(replies)

    def answer(prompt: str) -> str:
        if not queue:
            raise AssertionError(f"asked unexpectedly: {prompt}")
        return queue.pop(0)

    return answer


def _sign(
    tmp_path: Path,
    *replies: str,
    person: str = "Pat Example",
    setup: Any = None,
    values: Any = None,
    env: Any = None,
    **kwargs: Any,
) -> Any:
    return person_teach_authority(
        setup or _setup(),
        values or {"note": "hello"},
        person=person,
        key_dir=tmp_path / "keys",
        input_fn=_answers(*replies),
        out=lambda line: None,
        env=ENV if env is None else env,
        **kwargs,
    )


def test_approver_id_from_a_name() -> None:
    assert approver_id_for("Richard Abrich") == "richard.abrich"
    assert approver_id_for("  Jane  O'Neil ") == "jane.o.neil"
    with pytest.raises(PersonAuthorizationError):
        approver_id_for("   ")


def test_fresh_key_dir_starts_the_roster_and_signs(tmp_path: Path) -> None:
    setup = _setup(
        allow_origins=["http://127.0.0.1:9090/login"], constants=["testuser"]
    )
    authority_ = _sign(tmp_path, "yes", "yes", setup=setup)
    key_dir = tmp_path / "keys"
    assert (key_dir / APPROVER_KEY_DIR / "pat.example.pem").is_file()
    result = ta.verify(
        authority_.statement, key_dir=key_dir, root=authority_.approver_root
    )
    assert result.ok, result.detail
    st = result.statement
    assert st.authorizer == "pat.example"
    assert st.task.task_id == "skill-0123456789abcdef"
    # No input value is spelled out, in the summary or the inputs.
    assert st.task.summary == "Add a note with the text {note}"
    assert st.inputs["note"].sha256 == ta.value_sha256("hello")
    assert st.inputs["note"].value is None
    assert st.purposes == ["teach", "repair"]
    assert st.origins == ["https://notes.example.test", "http://127.0.0.1:9090"]
    assert [c.value for c in st.constants] == ["Notes", "testuser"]
    assert st.writes.identity["list"].value == "demo"
    # The same check admission runs: the authority verifies for its task, and
    # the scope binds with the run's values.
    assert authority_.verify(purpose="teach", task_id="skill-0123456789abcdef").ok
    authority_.scope(
        purpose="teach", task_id="skill-0123456789abcdef", params={"note": "hello"}
    )
    with pytest.raises(ta.TeachAuthorizationError):
        authority_.scope(
            purpose="teach", task_id="skill-0123456789abcdef", params={"note": "other"}
        )


def test_a_secret_value_is_never_written(tmp_path: Path) -> None:
    setup = _setup()
    setup.parameters = ("note", "password")
    authority_ = _sign(
        tmp_path,
        "yes",
        "yes",
        setup=setup,
        values={"note": "hello", "password": "hunter2-secret"},
    )
    for path in (tmp_path / "keys").rglob("*"):
        if path.is_file():
            assert b"hunter2-secret" not in path.read_bytes()
    assert authority_.verify(purpose="teach", task_id="skill-0123456789abcdef").ok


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


def test_a_task_that_cant_be_bound_refuses_before_any_key(tmp_path: Path) -> None:
    with pytest.raises(PersonAuthorizationError) as exc:
        _sign(tmp_path, "yes", "yes", setup=_setup(expect={"patient id": "7"}))
    assert exc.value.code == "teach_auth_malformed"
    assert not (tmp_path / "keys").exists()


def test_a_second_run_reuses_the_persons_key(tmp_path: Path) -> None:
    first = _sign(tmp_path, "yes", "yes")
    # The roster exists now, so only the statement prompt is asked.
    second = _sign(tmp_path, "yes")
    assert second.approver_root == first.approver_root
    assert second.statement != first.statement
    assert second.verify(purpose="teach", task_id="skill-0123456789abcdef").ok


def test_a_retry_reuses_the_statement_kept_beside_the_draft(tmp_path: Path) -> None:
    first = _sign(tmp_path, "yes", "yes")
    kept = tmp_path / "program" / "teach-authorization"
    ta.copy_into(first.statement, kept)
    # Nothing is asked: the kept statement still verifies, so it is reused and
    # the draft's copy_into sees the same bytes.
    again = _sign(tmp_path, kept_dir=kept)
    assert again.statement == kept / ta.STATEMENT_FILE
    assert again.kept_in(kept).statement == kept / ta.STATEMENT_FILE


def test_a_kept_statement_that_no_longer_verifies_says_what_to_remove(
    tmp_path: Path,
) -> None:
    first = _sign(tmp_path, "yes", "yes")
    kept = tmp_path / "program" / "teach-authorization"
    ta.copy_into(first.statement, kept)
    (kept / ta.STATEMENT_FILE).write_text(
        (kept / ta.STATEMENT_FILE).read_text().replace("demo", "demx")
    )
    with pytest.raises(PersonAuthorizationError) as exc:
        _sign(tmp_path, kept_dir=kept)
    assert exc.value.code == "teach_auth_pending_draft"
    assert str(tmp_path / "program") in exc.value.message


def test_someone_elses_roster_is_never_joined(tmp_path: Path) -> None:
    _sign(tmp_path, "yes", "yes", person="Pat Example")
    with pytest.raises(PersonAuthorizationError) as exc:
        _sign(tmp_path, "yes", person="Sam Other")
    assert exc.value.code == "teach_auth_unknown_signer"
    assert "jit approver add --principal sam.other" in exc.value.message
    assert not (tmp_path / "keys" / APPROVER_KEY_DIR / "sam.other.pem").exists()


def _planted_roster(key_dir: Path) -> str:
    """A roster rooted in another key that lists Pat with Pat's real key."""

    pat = authority.generate_encrypted_key(
        key_dir / APPROVER_KEY_DIR / "pat.example.pem", env=ENV
    )
    other_path = key_dir / "other.pem"
    authority.generate_encrypted_key(other_path, env=ENV)
    other = authority.load_encrypted_key(other_path, env=ENV)
    root = authority.public_hex(other)
    roster.init_root(
        key_dir,
        principal="mal.lory",
        public_key=root,
        sign=roster.file_key_signer(other),
    )
    roster.add_approver(
        key_dir,
        root,
        principal="pat.example",
        public_key=pat,
        signed_by="mal.lory",
        sign=roster.file_key_signer(other),
    )
    return root


def test_an_unpinned_roster_must_be_rooted_in_the_persons_key(tmp_path: Path) -> None:
    root = _planted_roster(tmp_path / "keys")
    with pytest.raises(PersonAuthorizationError) as exc:
        _sign(tmp_path, "yes")
    assert "--approver-root" in exc.value.message
    assert not list((tmp_path / "keys").rglob(ta.STATEMENT_FILE))
    # Pinning that root is an explicit choice to trust it.
    pinned = _sign(tmp_path, "yes", approver_root=root)
    assert pinned.approver_root == root


def test_a_pin_on_a_fresh_key_dir_refuses_before_creating(tmp_path: Path) -> None:
    with pytest.raises(PersonAuthorizationError) as exc:
        _sign(tmp_path, env={**ENV, roster.ROOT_ENV: "ab" * 32})
    assert exc.value.code == "approver_root_conflict"
    assert not (tmp_path / "keys").exists()


# -- the CLI wiring --------------------------------------------------------------


def _cli(monkeypatch: pytest.MonkeyPatch, setup: Any, signer: Any, *extra: str) -> Any:
    from openadapt_flow.integrations.agents import providers, recording
    from openadapt_flow.wrap import cli
    from openadapt_flow.wrap import person_authorization as pa

    monkeypatch.setattr(recording, "load_task", lambda *_a, **_k: setup)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.sys.stderr, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(pa, "person_teach_authority", signer)
    monkeypatch.setattr(
        providers,
        "build_agent",
        lambda *_a, **_k: SimpleNamespace(requires_model_key=False),
    )
    parser = cli.build_parser()
    args = parser.parse_args(
        ["--task", "task.json", "--person", "Pat Example", "--param", "note=hello"]
        + list(extra)
    )
    return cli, parser, args


def _missing(setup: Any) -> Any:
    setup.cache.server = lambda *_: None
    return setup


def test_wrap_person_signs_before_the_agent_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = _missing(_setup())
    calls: list[dict[str, Any]] = []
    signed = object()

    def signer(task: Any, values: dict[str, str], **kwargs: Any) -> Any:
        calls.append({"values": values, **kwargs})
        return signed

    monkeypatch.setenv("OPENADAPT_FLOW_SECRET_PASSWORD", "from-env")
    setup.parameters = ("note", "password")
    cli, parser, args = _cli(monkeypatch, setup, signer, "--max-cost-usd", "2")
    task = cli._task(args, parser)
    assert task.agent is not None
    assert len(calls) == 1
    # The values the run uses, sign-in inputs from the environment included.
    assert calls[0]["values"] == {"note": "hello", "password": "from-env"}
    assert calls[0]["person"] == "Pat Example"
    assert setup.cache.common["teach_authorization"] is signed


def test_wrap_person_checks_the_run_before_asking_to_sign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def signer(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("must not ask to sign")

    cli, parser, args = _cli(monkeypatch, _missing(_setup()), signer)
    with pytest.raises(SystemExit):  # no --max-cost-usd
        cli._task(args, parser)


def test_wrap_person_refusal_stops_before_the_agent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = _missing(_setup())

    def signer(*_a: Any, **_k: Any) -> Any:
        raise PersonAuthorizationError("teach_auth_declined", "not signed")

    cli, parser, args = _cli(monkeypatch, setup, signer, "--max-cost-usd", "2")
    with pytest.raises(SystemExit) as exc:
        cli._task(args, parser)
    assert exc.value.code == 2
    assert "teach_auth_declined" in capsys.readouterr().err
    assert "teach_authorization" not in setup.cache.common


def test_wrap_person_with_a_given_authorization_signs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = _missing(_setup())
    given = object()
    setup.cache.common["teach_authorization"] = given

    def signer(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("must not ask to sign")

    cli, parser, args = _cli(monkeypatch, setup, signer, "--max-cost-usd", "2")
    cli._task(args, parser)
    assert setup.cache.common["teach_authorization"] is given


def test_a_retry_with_other_values_is_not_given_the_old_statement(
    tmp_path: Path,
) -> None:
    first = _sign(tmp_path, "yes", "yes")
    kept = tmp_path / "program" / "teach-authorization"
    ta.copy_into(first.statement, kept)
    with pytest.raises(PersonAuthorizationError) as exc:
        _sign(tmp_path, kept_dir=kept, values={"note": "another value"})
    assert exc.value.code == "teach_auth_pending_draft"
    assert "same values" in exc.value.message
