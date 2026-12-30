"""Job identity: one digest per job, whichever worker does it."""

from __future__ import annotations

import base64
import copy
import importlib.util
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

pytest.importorskip("cryptography")

import openadapt_types as t  # noqa: E402
from openadapt_types import receipt as r  # noqa: E402

VECTORS = Path(__file__).parent / "vectors"
_spec = importlib.util.spec_from_file_location(
    "job_vector_generate", VECTORS / "record-run-v1" / "generate.py"
)
gen = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(gen)

WORKERS = ("compiled_replay", "local_vlm", "external_agent")
DIGEST = "sha256:" + "a" * 64
BINDING = {
    "job_digest": DIGEST,
    "obligation_id": "item-1",
    "attempt_id": "item-1-a1",
    "worker_kind": "human",
}


def _registry():
    return r.parse_registry(gen.REGISTRY)


def _bound(binding, outcome="VERIFIED"):
    statement = gen.statement(outcome)
    statement["predicate"]["job_binding"] = binding
    return statement


def test_every_worker_signs_the_same_job_and_item_with_its_own_attempt():
    """Read back from verified receipts, not from the bindings that made them."""
    digests = {}
    for job in gen.JOBS:
        seen = []
        for n, worker in enumerate(WORKERS, 1):
            # Each worker parses the job for itself, with its keys in another order.
            raw = json.loads(gen.JOBS[job].model_dump_json())
            raw = dict(sorted(raw.items(), reverse=n % 2 == 0))
            spec = t.JobSpecification.model_validate(raw)
            binding = t.JobBinding(
                job_digest=t.compute_job_digest(spec),
                obligation_id=f"{job}-item-0001",
                attempt_id=f"{job}-attempt-{n}",
                worker_kind=worker,
            )
            statement = _bound(binding.wire_dict())
            # Another worker runs another program with other steps.
            statement["predicate"]["program"]["version_sha256"] = str(n) * 64
            statement["predicate"]["model_calls"] = n - 1
            checked = r.verify_receipt(
                r.sign_statement(statement, [gen.signer("this_computer")]), _registry()
            )
            assert checked.ok, checked.detail
            seen.append(checked.statement["predicate"]["job_binding"])
        assert {b["worker_kind"] for b in seen} == set(WORKERS)
        assert len({b["job_digest"] for b in seen}) == 1
        assert len({b["obligation_id"] for b in seen}) == 1
        assert len({b["attempt_id"] for b in seen}) == len(WORKERS)
        digests[job] = seen[0]["job_digest"]
    assert len(set(digests.values())) == 2


def test_the_job_digest_cases():
    on_disk = json.loads((VECTORS / "job-spec-v1" / "cases.json").read_text())
    assert on_disk == gen.job_spec_cases()
    for case in on_disk["cases"]:
        spec = t.JobSpecification.model_validate_json(json.dumps(case["spec"]))
        assert t.compute_job_digest(spec) == case["job_digest"]
        assert (
            t.compute_salted_job_digest(case["job_digest"], case["salt"])
            == case["salted_job_digest"]
        )


@pytest.mark.parametrize(
    "change",
    [
        {"job_id": "other"},
        {"title": "Other"},
        {"required_outcomes": ("Other.",)},
        {"prohibited_changes": ()},
        {"approval_policy": "Other."},
        {"stop_rules": ()},
        {"minimum_check": "independent_readback"},
        {"deadline_hours": None},
    ],
)
def test_changing_the_job_changes_its_digest(change):
    base = gen.JOBS["intake"]
    other = t.JobSpecification.model_validate({**base.model_dump(), **change})
    assert t.compute_job_digest(other) != t.compute_job_digest(base)


def test_a_whole_number_deadline_has_one_digest():
    base = gen.JOBS["intake"].model_dump()
    one, two = (
        t.JobSpecification.model_validate({**base, "deadline_hours": hours})
        for hours in (24, 24.0)
    )
    assert t.compute_job_digest(one) == t.compute_job_digest(two)


@pytest.mark.parametrize(
    "change",
    [
        {"steps": ["click"]},
        {"coordinates": [1, 2]},
        {"worker_kind": "human"},
        {"schema_version": "openadapt.job-spec/v2"},
        {"job_id": ""},
        {"title": "  "},
        {"required_outcomes": ()},
        {"required_outcomes": ("",)},
        {"approval_policy": ""},
        {"minimum_check": "none"},
        {"deadline_hours": 0},
        {"deadline_hours": -1},
        {"deadline_hours": float("inf")},
        {"deadline_hours": float("nan")},
        {"deadline_hours": True},
    ],
)
def test_a_bad_specification_is_refused(change):
    with pytest.raises(ValidationError):
        t.JobSpecification.model_validate({**gen.JOBS["intake"].model_dump(), **change})


@pytest.mark.parametrize(
    "change",
    [
        {"extra": 1},
        {"job_digest": "a" * 64},
        {"job_digest": "sha256:" + "A" * 64},
        {"job_digest": DIGEST + "\n"},
        {"obligation_id": ""},
        {"obligation_id": "a name"},
        {"obligation_id": "https://example.test/1"},
        {"obligation_id": "a" * 81},
        {"attempt_id": ""},
        {"attempt_id": "x\n"},
        {"worker_kind": "robot"},
        {"salted_job_digest": "x"},
    ],
)
def test_a_bad_binding_is_refused_alone_and_when_signing(change):
    with pytest.raises(ValidationError):
        t.JobBinding.model_validate({**BINDING, **change})
    with pytest.raises(ValueError):
        r.statement_payload(_bound({**BINDING, **change}))


def test_the_salted_digest():
    salted = t.compute_salted_job_digest(DIGEST, "s1")
    assert salted == t.compute_salted_job_digest(DIGEST, "s1")
    assert salted not in (DIGEST, t.compute_salted_job_digest(DIGEST, "s2"))
    assert t.JobBinding(**BINDING, salted_job_digest=salted).salted_job_digest == salted
    with pytest.raises(ValueError):
        t.compute_salted_job_digest("a" * 64, "s1")
    with pytest.raises(ValueError):
        t.compute_salted_job_digest(DIGEST, "")


def test_a_receipt_without_a_binding_is_byte_identical():
    vector = json.loads((VECTORS / "record-run-v1" / "valid.json").read_text())
    payload = base64.b64decode(vector["document"]["payload"])
    assert b"job_binding" not in payload
    assert r.statement_payload(json.loads(payload)) == payload


def test_a_follow_up_keeps_the_job_and_cannot_change_it():
    sent, _ = gen._confirmed("sent")
    sent["predicate"]["job_binding"] = gen.job_binding()
    original = r.sign_statement(sent, [gen.signer("this_computer")])
    confirmations = gen._confirmed("acknowledged")[0]["predicate"]["confirmations"]
    update = r.follow_up_statement(original, 1, confirmations)
    assert update["predicate"]["job_binding"] == gen.job_binding()

    def chain(statement):
        signed = r.sign_statement(statement, [gen.signer("this_computer")])
        return r.verify_chain(original, [signed], _registry())

    assert chain(update).ok
    other = copy.deepcopy(update)
    other["predicate"]["job_binding"]["attempt_id"] = "another"
    assert chain(other).reason == "changed_original"
    dropped = copy.deepcopy(update)
    del dropped["predicate"]["job_binding"]
    assert chain(dropped).reason == "changed_original"


ORDERED = ("required_outcomes", "prohibited_changes", "stop_rules")


@pytest.mark.parametrize("name", ORDERED)
@pytest.mark.parametrize(
    "unordered", [{"A.", "B."}, frozenset({"A.", "B."}), {"A.": 1, "B.": 2}.keys()]
)
def test_an_unordered_list_is_refused(name, unordered):
    """A set's order varies with PYTHONHASHSEED, and list order counts."""
    fields = {**gen.JOBS["intake"].model_dump(), name: unordered}
    with pytest.raises(ValidationError, match="list or tuple"):
        t.JobSpecification.model_validate(fields)
    with pytest.raises(ValidationError, match="list or tuple"):
        t.JobSpecification(**fields)


@pytest.mark.parametrize("name", ORDERED)
def test_a_list_and_a_tuple_give_one_digest(name):
    base = gen.JOBS["intake"].model_dump()
    one, two = (
        t.compute_job_digest(
            t.JobSpecification.model_validate({**base, name: kind(("A.", "B."))})
        )
        for kind in (list, tuple)
    )
    assert one == two


@pytest.mark.parametrize(
    "change",
    [
        {"required_outcomes": {"A.", "B."}},
        {"required_outcomes": ()},
        {"title": " "},
        {"deadline_hours": -1.0},
        {"minimum_check": "none"},
        {"steps": ["click"]},
    ],
)
def test_a_copied_specification_is_checked_before_it_is_digested(change):
    """``model_copy(update=...)`` doesn't validate."""
    copied = gen.JOBS["intake"].model_copy(update=change)
    with pytest.raises(ValidationError):
        t.compute_job_digest(copied)


def test_a_valid_copy_keeps_its_digest():
    spec = gen.JOBS["intake"]
    assert t.compute_job_digest(spec.model_copy()) == t.compute_job_digest(spec)
    with pytest.raises(ValidationError):
        t.compute_job_digest(t.JobSpecification.model_construct(job_id="x"))


@pytest.mark.parametrize(
    "change", [{"obligation_id": "a name"}, {"worker_kind": "robot"}, {"extra": 1}]
)
def test_a_copied_binding_is_checked_again(change):
    copied = t.JobBinding(**BINDING).model_copy(update=change)
    with pytest.raises(ValidationError):
        t.JobBinding.model_validate(copied)
    with pytest.raises(ValueError):
        r.statement_payload(_bound(copied))
