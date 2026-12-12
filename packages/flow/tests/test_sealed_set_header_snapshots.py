"""One header snapshot, one writer handle.

A rewrap replacement is decoded exactly as ``read_header`` reads it back; a
reopened writer's header revision comes from the bytes it opened; a report
read checks and reads through one registered writer; and ``seal_run`` reads
its report only through a writer whose header is still the one on disk.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

pytest.importorskip("cryptography")

from openadapt_flow import at_rest, crypto, sealed_set  # noqa: E402
from openadapt_flow.key_rotation import RotationError, plan_rewrap, rewrap  # noqa: E402
from openadapt_flow.offline_seal import LocalSealError, seal_run  # noqa: E402
from openadapt_flow.receipt_record import report_bytes_or_refuse  # noqa: E402

from .test_key_rotation import NEW, OLD, fixture  # noqa: E402
from .test_synthetic_receipts import (  # noqa: E402
    _encrypted_env,
    _encrypted_run,
    _unfinished_encrypted_run,
)


@pytest.fixture
def encrypted(tmp_path, monkeypatch):
    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _reformat_header(root) -> bytes:
    """The same header, other bytes: a header rotated out of band."""
    path = root / sealed_set.HEADER
    path.write_bytes(json.dumps(json.loads(path.read_bytes()), indent=4).encode())
    return path.read_bytes()


@pytest.mark.parametrize(
    "encode",
    [
        lambda raw: b"\xef\xbb\xbf" + raw,
        lambda raw: raw.decode("utf-8").encode("utf-16"),
    ],
    ids=["utf8_bom", "utf16"],
)
def test_rewrap_refuses_a_replacement_read_header_would_refuse(tmp_path, encode):
    root = fixture(tmp_path)
    plan = plan_rewrap(root, old_key=OLD, new_key=NEW, key_id="synthetic-kek-2")
    raw = encode(plan.replacement)
    plan = replace(plan, replacement=raw, replacement_header_sha256=_sha(raw))
    before = (root / sealed_set.HEADER).read_bytes()
    with pytest.raises(RotationError, match="replacement_header_invalid"):
        rewrap(plan, old_key=OLD, new_key=NEW, commit=True)
    assert (root / sealed_set.HEADER).read_bytes() == before


def test_a_reopened_writer_holds_the_revision_of_the_header_it_opened(
    tmp_path, monkeypatch, encrypted
):
    run = _encrypted_run(tmp_path, "finished")
    opened_from = (run / sealed_set.HEADER).read_bytes()
    real = sealed_set._open_index

    def rotate_after_read(*args, **kwargs):
        _reformat_header(run)
        return real(*args, **kwargs)

    monkeypatch.setattr(sealed_set, "_open_index", rotate_after_read)
    writer = sealed_set.SealedSetWriter(
        run, "run", crypto.resolve_key(None), resume=True
    )
    monkeypatch.setattr(sealed_set, "_open_index", real)
    assert writer._header_revision == _sha(opened_from)
    with pytest.raises(sealed_set.SealedSetError, match="header changed"):
        writer.write("report.json", b"{}")


def test_a_resumed_unfinished_writer_holds_the_revision_it_authenticated(
    tmp_path, monkeypatch, encrypted
):
    run = _unfinished_encrypted_run(tmp_path, "unfinished")
    opened_from = (run / sealed_set.HEADER).read_bytes()
    real = sealed_set._open_v3

    def rotate_after_read(*args, **kwargs):
        key = real(*args, **kwargs)
        _reformat_header(run)
        return key

    monkeypatch.setattr(sealed_set, "_open_v3", rotate_after_read)
    writer = sealed_set.SealedSetWriter(
        run, "run", crypto.resolve_key(None), resume=True
    )
    monkeypatch.setattr(sealed_set, "_open_v3", real)
    assert writer._header_revision == _sha(opened_from)
    with pytest.raises(sealed_set.SealedSetError, match="header changed"):
        writer.write("report.json", b"{}")


class _SwapsAfterFirstLookup(dict):
    """The registry: the checked writer first, a stale one on any later get."""

    def __init__(self, root, checked, stale):
        super().__init__({root: checked})
        self.stale = stale
        self.gets = 0

    def get(self, key, default=None):
        self.gets += 1
        return super().get(key, default) if self.gets == 1 else self.stale


def test_a_report_read_checks_and_reads_through_one_writer(
    tmp_path, monkeypatch, encrypted
):
    run = _encrypted_run(tmp_path, "finished")
    writer = sealed_set.SealedSetWriter(
        run, "run", crypto.resolve_key(None), resume=True
    )
    expected = writer.read_bytes("report.json")
    stale = SimpleNamespace(
        root=run,
        _header_revision="0" * 64,
        read_bytes=lambda rel: b'{"stale": true}',
        is_file=lambda rel: True,
        is_dir=lambda rel: False,
        recorded=lambda rel: True,
    )
    registry = _SwapsAfterFirstLookup(sealed_set._abs(run), writer, stale)
    monkeypatch.setattr(sealed_set, "_WRITERS", registry)
    assert report_bytes_or_refuse(run) == expected
    assert registry.gets == 1


def test_seal_run_refuses_a_report_read_through_a_stale_writer(
    tmp_path, monkeypatch, encrypted
):
    run = _encrypted_run(tmp_path, "finished")
    writer = sealed_set.SealedSetWriter(
        run, "run", crypto.resolve_key(None), resume=True
    )
    _reformat_header(run)  # rotated out of band under the open writer

    def no_key():
        raise AssertionError("a key was opened for a report it can't trust")

    sealed_set.register_writer(writer)
    try:
        with pytest.raises(LocalSealError) as exc:
            seal_run(run, home=tmp_path / "home", signer_factory=no_key)
    finally:
        sealed_set.unregister_writer(writer)
    assert exc.value.code == "report_unreadable"


def test_seal_run_names_a_missing_report(tmp_path):
    run = tmp_path / "no-report"
    run.mkdir()
    with pytest.raises(LocalSealError) as exc:
        seal_run(run, home=tmp_path / "home")
    assert exc.value.code == "report_missing"
