"""Tests for ``openadapt.wrap_contract``: option errors and capability reports."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import openadapt
from openadapt.simplex_transducer import SimplexTransducer, WriteAheadSagaLog
from openadapt.transducer_concurrency import SharedWorkLease
from openadapt.wrap_contract import WrapCapabilities, WrapOptionError


class _ActAgent:
    def act(self, observation: Any, task: Any, history: Any = None) -> Any:
        return {"type": "done"}


class _RunAgent:
    def run(self, task: str) -> str:
        return task


def _save(value: str) -> str:
    return value


def _contract(tmp_path: Path) -> Any:
    from openadapt.verify import Contract

    return Contract.from_dict(
        {
            "schema_version": "openadapt.verify/v1",
            "verifier": {
                "kind": "sql",
                "sqlite_database": str(tmp_path / "records.sqlite"),
                "sql_query": "SELECT * FROM notes",
            },
            "record": {"name": "notes", "match": ["value"], "fields": {"value": "v"}},
        },
        name="save",
    )


# -- options a path can't enforce --------------------------------------------


@pytest.mark.parametrize(
    "options",
    [
        {"check": lambda result: True},
        {"expect": lambda result: True},
        {"checked_how": "reopened"},
        {"ledger": "ledger.json"},
        {"idempotent": True},
        {"block_uncertain_retries": False},
        {"identity_keys": ["value"]},
        {"return_receipt": True},
        {"on_block": "return"},
        {"name": "save"},
        {"agent_id": "bot"},
    ],
)
def test_act_agent_rejects_options_the_transducer_cant_enforce(
    options: dict[str, Any],
) -> None:
    with pytest.raises(WrapOptionError) as info:
        openadapt.wrap(_ActAgent(), **options)
    message = str(info.value)
    assert "'transducer'" in message and f"{next(iter(options))}=" in message
    assert isinstance(info.value, ValueError) and isinstance(info.value, TypeError)


def test_act_agent_rejects_contract_and_a_signing_key(tmp_path: Path) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    with pytest.raises(WrapOptionError, match="contract="):
        openadapt.wrap(_ActAgent(), contract=_contract(tmp_path))
    with pytest.raises(WrapOptionError, match="signing_key=.*not signed"):
        openadapt.wrap(_ActAgent(), signing_key=Ed25519PrivateKey.generate())


def test_act_agent_accepts_defaults_and_its_own_options(tmp_path: Path) -> None:
    assert isinstance(openadapt.wrap(_ActAgent()), SimplexTransducer)
    wrapped = openadapt.wrap(
        _ActAgent(),
        signing_key=False,
        pinned={"value": "x"},
        identity_keys=(),
        block_uncertain_retries=True,
        wal=WriteAheadSagaLog(tmp_path / "wal.jsonl"),
        rung3_verifier=lambda o, t, s: True,
    )
    assert isinstance(wrapped, SimplexTransducer)


@pytest.mark.parametrize(
    "options",
    [
        {"rung3_verifier": lambda o, t, s: True},
        {"reopen_executor": lambda steps, o, s: None},
        {"wal": WriteAheadSagaLog()},
        {"fetch_observer": object()},
        {"protected_oracle_paths": ["tests/"]},
        {"require_work_identity": True},
    ],
)
@pytest.mark.parametrize(
    ("target", "path"), [(_save, "callable"), (_RunAgent(), "proxy")]
)
def test_functions_and_run_agents_reject_transducer_options(
    target: Any, path: str, options: dict[str, Any]
) -> None:
    with pytest.raises(WrapOptionError) as info:
        openadapt.wrap(target, **options)
    message = str(info.value)
    assert f"'{path}'" in message and f"{next(iter(options))}=" in message
    assert ".act" in message


def test_empty_collections_count_as_unset() -> None:
    assert callable(openadapt.wrap(_save, protected_oracle_paths=[]))


def test_decorator_form_checks_when_the_target_arrives() -> None:
    decorate = openadapt.wrap(check=lambda result: True)
    with pytest.raises(WrapOptionError, match="check="):
        decorate(_ActAgent())


def test_function_rejects_work_lease_with_settle_hint(tmp_path: Path) -> None:
    with pytest.raises(WrapOptionError, match="BoundedSettleAndReconcile"):
        openadapt.wrap(_save, work_lease=SharedWorkLease(tmp_path / "l.db"))


def test_auto_compile_rejects_require_work_identity() -> None:
    with pytest.raises(WrapOptionError, match="require_work_identity"):
        openadapt.wrap(_ActAgent(), auto_compile="w", require_work_identity=True)


# -- capability reports ------------------------------------------------------


def test_callable_capabilities_default_and_file_backed(tmp_path: Path) -> None:
    caps = openadapt.wrap(_save, signing_key=False).capabilities()
    assert isinstance(caps, WrapCapabilities)
    assert caps.to_dict() == {
        "dispatch_path": "callable",
        "durability": "memory_only",
        "shared_coordination": "process_local_only",
        "require_work_identity": False,
        "post_save_check": "none",
        "uncertain_submission": "hold_only",
        "evidence_signing": "unsigned",
    }
    checked = openadapt.wrap(
        _save,
        check=lambda result: True,
        ledger=tmp_path / "ledger.json",
        block_uncertain_retries=False,
        signing_key=False,
    ).capabilities()
    assert checked.durability == "file_ledger"
    assert checked.post_save_check == "caller_check"
    assert checked.uncertain_submission == "caller_handled"
    assert checked.shared_coordination == "none"


def test_callable_capabilities_report_a_signing_key() -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    caps = openadapt.wrap(
        _save, signing_key=Ed25519PrivateKey.generate()
    ).capabilities()
    assert caps.evidence_signing == "ed25519_local_key"


def test_proxy_and_contract_capabilities(tmp_path: Path) -> None:
    proxy = openadapt.wrap(_RunAgent(), checked_how="reopened", signing_key=False)
    caps = proxy.capabilities()
    assert caps.dispatch_path == "proxy" and caps.post_save_check == "reopened"

    pytest.importorskip("openadapt_flow.verifier")
    contracted = openadapt.wrap(_save, contract=_contract(tmp_path), signing_key=False)
    caps = contracted.capabilities()
    assert caps.dispatch_path == "contract"
    assert caps.post_save_check == "system_of_record"


def test_transducer_capabilities(tmp_path: Path) -> None:
    plain = openadapt.wrap(_ActAgent()).capabilities()
    assert plain.to_dict() == {
        "dispatch_path": "transducer",
        "durability": "memory_only",
        "shared_coordination": "process_local_only",
        "require_work_identity": False,
        "post_save_check": "verification_frame",
        "uncertain_submission": "hold_only",
        "evidence_signing": "unsigned",
    }
    leased = openadapt.wrap(
        _ActAgent(),
        wal=WriteAheadSagaLog(tmp_path / "wal.jsonl"),
        work_lease=SharedWorkLease(tmp_path / "l.db"),
        require_work_identity=True,
        reopen_executor=lambda steps, o, s: None,
    ).capabilities()
    assert leased.durability == "persistent_wal"
    assert leased.shared_coordination == "sqlite_work_lease"
    assert leased.require_work_identity is True
    assert leased.post_save_check == "screen_readback"
    assert leased.uncertain_submission == "hold_and_reconcile"
    lease_only = openadapt.wrap(
        _ActAgent(),
        work_lease=SharedWorkLease(tmp_path / "l2.db"),
    ).capabilities()
    assert lease_only.shared_coordination == "sqlite_work_lease"
    assert lease_only.uncertain_submission == "hold_only"


def test_auto_compile_capabilities(tmp_path: Path) -> None:
    compiler = openadapt.wrap(
        _ActAgent(),
        auto_compile={"workflow_id": "w", "cache_dir": tmp_path},
        signing_key=False,
        work_lease=SharedWorkLease(tmp_path / "l.db"),
    )
    caps = compiler.capabilities()
    assert caps.dispatch_path == "auto_compile"
    assert caps.durability == "file_ledger"
    assert caps.shared_coordination == "sqlite_work_lease"
    assert caps.post_save_check == "screen_readback"
    assert caps.uncertain_submission == "hold_and_reconcile"
    assert caps.evidence_signing == "unsigned"


def test_report_reads_in_plain_english() -> None:
    caps = openadapt.wrap(_save, signing_key=False).capabilities()
    report = str(caps)
    assert report == caps.format_report()
    assert report.splitlines()[0] == "Path: callable"
    assert "a restart forgets them" in report
    assert "Saves are not checked after they are sent." in report
    assert "Receipts are not signed." in report
    with pytest.raises(AttributeError):
        caps.durability = "file_ledger"  # type: ignore[misc]


def test_exports() -> None:
    assert openadapt.WrapCapabilities is WrapCapabilities
    assert openadapt.WrapOptionError is WrapOptionError
    assert "WrapCapabilities" in openadapt.__all__
