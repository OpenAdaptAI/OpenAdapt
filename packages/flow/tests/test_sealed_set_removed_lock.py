"""A run's lock file removed after finalize leaves the index on re-finalize,
so the set still plans a rewrap instead of reading as unfinalized."""

from __future__ import annotations

import pytest

pytest.importorskip("cryptography")

from openadapt_flow import sealed_set  # noqa: E402
from openadapt_flow.key_rotation import plan_rewrap  # noqa: E402

from .test_key_rotation import NEW, OLD  # noqa: E402


def _run_with_lock(tmp_path):
    root = tmp_path / "run"
    writer = sealed_set.SealedSetWriter(root, "run", OLD)
    writer.write("report.json", b"synthetic-run-report-r25")
    (root / ".durable_state.lock").write_bytes(b"")
    writer.finalize(adopt_external=True)
    assert ".durable_state.lock" in sealed_set.SealedSet.open(root, OLD).indexed
    return root, writer


def test_refinalizing_after_a_lock_is_removed_still_plans_a_rewrap(tmp_path):
    root, writer = _run_with_lock(tmp_path)
    (root / ".durable_state.lock").unlink()
    writer.finalize(adopt_external=True)
    assert ".durable_state.lock" not in sealed_set.SealedSet.open(root, OLD).indexed
    plan_rewrap(root, old_key=OLD, new_key=NEW, key_id="synthetic-kek-r25")


def test_a_reopened_writer_drops_a_removed_lock_on_finalize(tmp_path):
    root, _ = _run_with_lock(tmp_path)
    (root / ".durable_state.lock").unlink()
    reopened = sealed_set.SealedSetWriter(root, "run", OLD, resume=True)
    reopened.finalize(adopt_external=True)
    plan_rewrap(root, old_key=OLD, new_key=NEW, key_id="synthetic-kek-r25")
