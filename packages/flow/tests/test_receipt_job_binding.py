"""A run's receipt can name its job (``predicate.job_binding``)."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("cryptography")
# A published openadapt-types may be older; CI installs packages/types.
pytest.importorskip("openadapt_types.job_spec")

from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey,
)
from openadapt_types import JobBinding  # noqa: E402
from openadapt_types import receipt as r  # noqa: E402

from openadapt_flow import __version__, _receipt_statement  # noqa: E402
from openadapt_flow.receipt_record import (  # noqa: E402
    ReceiptRecordError,
    write_receipt_record,
)
from openadapt_flow.seal_keys import SoftwareSigner  # noqa: E402

from .test_handoff import REPORT  # noqa: E402

BINDING = JobBinding(
    job_digest="sha256:" + "a" * 64,
    obligation_id="item-0001",
    attempt_id="item-0001-attempt-1",
    worker_kind="compiled_replay",
)


@pytest.fixture
def write(tmp_path: Path):
    run = tmp_path / "run"
    run.mkdir()
    (run / "report.json").write_text(json.dumps(REPORT))
    signer = SoftwareSigner(Ed25519PrivateKey.generate(), "generated")

    def call(**kwargs):
        return write_receipt_record(run, signer=signer, home=tmp_path, **kwargs)

    call.run = run
    call.registry = [
        r.RoleKey(
            r.key_id(signer.public_raw()),
            signer.registry_entry()["public_key"],
            "this_computer",
        )
    ]
    return call


def _predicate(envelope) -> dict:
    return json.loads(base64.b64decode(envelope["payload"]))["predicate"]


@pytest.mark.parametrize("binding", [BINDING, BINDING.wire_dict()])
def test_the_receipt_and_its_card_carry_the_signed_binding(write, binding):
    envelope = write(job_binding=binding)
    card = json.loads((write.run / "receipt.card.json").read_text())
    for document in (envelope, card):
        checked = r.verify_receipt(document, write.registry)
        assert checked.ok, checked.detail
        assert checked.statement["predicate"]["job_binding"] == BINDING.wire_dict()


def test_a_receipt_without_a_job_has_no_binding(write):
    assert "job_binding" not in _predicate(write())


def test_a_signed_binding_is_kept_and_never_replaced(write):
    first = write(job_binding=BINDING)
    assert write(job_binding=BINDING) == first
    assert write() == first  # this caller names no job: the signed one stands
    other = BINDING.model_copy(update={"attempt_id": "item-0001-attempt-2"})
    with pytest.raises(ReceiptRecordError) as info:
        write(job_binding=other)
    assert info.value.code == "already_signed"
    assert json.loads((write.run / "receipt.json").read_text()) == first


def test_a_binding_is_never_silently_left_off_an_existing_receipt(write):
    write()
    with pytest.raises(ReceiptRecordError) as info:
        write(job_binding=BINDING)
    assert info.value.code == "already_signed"


@pytest.mark.parametrize("change", [{"extra": 1}, {"obligation_id": "Jane Doe"}])
def test_an_invalid_binding_writes_no_receipt_and_quotes_no_value(write, change):
    with pytest.raises(ReceiptRecordError) as info:
        write(job_binding={**BINDING.wire_dict(), **change})
    assert info.value.code == "invalid_job_binding"
    assert "Jane" not in str(info.value) and info.value.__cause__ is None
    assert not (write.run / "receipt.json").exists()


def test_types_without_job_bindings_refuse_one(write, monkeypatch):
    monkeypatch.setitem(sys.modules, "openadapt_types.job_spec", None)
    with pytest.raises(ReceiptRecordError) as info:
        write(job_binding=BINDING)
    assert info.value.code == "job_binding_unsupported"


@pytest.mark.parametrize(
    "change",
    [
        {"obligation_id": "Jane Doe"},
        {"worker_kind": "Jane"},
        {"job_digest": None},
        {"extra": "Jane"},
    ],
)
def test_a_copied_binding_is_checked_like_a_mapping(write, change):
    """``model_copy(update=...)`` doesn't validate, so the writer does."""
    with pytest.raises(ReceiptRecordError) as info:
        write(job_binding=BINDING.model_copy(update=change))
    assert info.value.code == "invalid_job_binding"
    assert "Jane" not in str(info.value) and info.value.__cause__ is None
    assert not list(write.run.glob("receipt*"))


def _confirmation(fields: int) -> dict:
    keys = ["counterparty", "observed_at", *(f"field.{n}" for n in range(fields))]
    return {
        "kind": "counterparty_confirmation",
        "for_step": None,
        "system_kind": "other",
        "read_method": "api",
        "state": "sent",
        "strength": "none",
        "differing_count": 0,
        "commitments": {key: "c" * 64 for key in keys},
    }


def _padded(monkeypatch, size: int) -> JobBinding:
    """Make the run's statement large, and return the binding whose ids bring
    its signed payload to exactly ``size`` bytes."""
    build = _receipt_statement.build_statement
    counts = [32] * 20 + [0] * 6

    def padded(*args, **kwargs):
        statement, openings = build(*args, **kwargs)
        statement["predicate"]["confirmations"] = [_confirmation(n) for n in counts]
        return statement, openings

    monkeypatch.setattr(_receipt_statement, "build_statement", padded)
    short = BINDING.model_copy(update={"obligation_id": "i", "attempt_id": "a"})

    def missing() -> int:
        statement, _ = padded(
            REPORT, "0" * 64, flow_version=__version__, job_binding=short
        )
        return size - len(r.statement_payload(statement))

    # A field adds fewer bytes than the two ids can (79 each), so this ends.
    for index in range(20, len(counts)):
        while counts[index] < 32 and missing() > 158:
            counts[index] += 1
    left = missing()
    assert 0 <= left <= 158
    first = min(left, 79)
    return BINDING.model_copy(
        update={
            "obligation_id": "i" * (1 + first),
            "attempt_id": "a" * (1 + left - first),
        }
    )


def test_the_largest_receipt_a_verifier_reads_is_written(write, monkeypatch):
    envelope = write(job_binding=_padded(monkeypatch, r.MAX_PAYLOAD_BYTES))
    assert len(base64.b64decode(envelope["payload"])) == r.MAX_PAYLOAD_BYTES == 65_536
    card = json.loads((write.run / "receipt.card.json").read_text())
    for document in (envelope, card):
        checked = r.verify_receipt(document, write.registry)
        assert checked.ok, checked.detail


def test_a_receipt_one_byte_too_large_is_refused_and_writes_nothing(write, monkeypatch):
    before = sorted(p.name for p in write.run.iterdir())
    binding = _padded(monkeypatch, r.MAX_PAYLOAD_BYTES + 1)
    signed = []
    monkeypatch.setattr(SoftwareSigner, "sign", lambda self, data: signed.append(data))
    with pytest.raises(ReceiptRecordError) as info:
        write(job_binding=binding)
    assert info.value.code == "receipt_too_large"
    assert "65537 bytes" in str(info.value)
    assert signed == []
    after = sorted(p.name for p in write.run.iterdir())
    assert [n for n in after if "lock" not in n] == before
