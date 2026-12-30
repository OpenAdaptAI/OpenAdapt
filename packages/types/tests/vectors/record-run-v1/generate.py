"""Regenerate the record/run/v1 test vectors: ``python generate.py``.

The keys are derived from public labels (``sha256("openadapt receipt test
vector: <role>")``), so they are test keys anyone can recompute, never
secrets. Salts are derived the same way, so the output is byte-stable.
Run it from any directory; it writes next to itself.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))

from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey,
)
from cryptography.hazmat.primitives.serialization import (  # noqa: E402
    Encoding,
    PublicFormat,
)

from openadapt_types import job_spec as j  # noqa: E402
from openadapt_types import receipt as r  # noqa: E402


def _key(label: str) -> Ed25519PrivateKey:
    seed = hashlib.sha256(f"openadapt receipt test vector: {label}".encode()).digest()
    return Ed25519PrivateKey.from_private_bytes(seed)


def _raw(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _salts():
    counter = [0]

    def make() -> str:
        counter[0] += 1
        return hashlib.sha256(f"vector salt {counter[0]}".encode()).hexdigest()

    return make


KEYS = {
    label: _key(label)
    for label in ("this_computer", "customer_key", "openadapt_cloud", "demo", "stranger")
}
IDS = {label: r.key_id(_raw(key)) for label, key in KEYS.items()}


def signer(label: str):
    return IDS[label], KEYS[label].sign


REGISTRY = {
    "schema": r.REGISTRY_SCHEMA,
    "keys": [
        {
            "key_id": IDS[label],
            "public_key": base64.b64encode(_raw(KEYS[label])).decode(),
            "role": label,
            "status": "active",
            **({"org": "Example Clinic"} if label == "customer_key" else {}),
        }
        for label in ("this_computer", "customer_key", "openadapt_cloud", "demo")
    ],
}


def statement(outcome: str = "VERIFIED", commitments=None) -> dict:
    lines = [
        {
            "step": 2,
            "target_kind": "gui",
            "operation": "write",
            "check": "confirmed",
            "strength": "read_back",
            "not_checked": [],
        },
        {
            "step": 4,
            "target_kind": "gui",
            "operation": "irreversible_write",
            "check": "confirmed" if outcome == "VERIFIED" else "refuted",
            "strength": "read_back",
            "not_checked": ["field_values"],
        },
    ]
    tally = {k: sum(1 for x in lines if x["check"] == k) for k in ("confirmed", "refuted", "not_checked")}
    return {
        "_type": r.STATEMENT_TYPE,
        "subject": [
            {"name": "report.json", "digest": {"sha256": "1" * 64}},
            {"name": "bundle", "digest": {"sha256": "2" * 64}},
        ],
        "predicateType": r.PREDICATE_TYPE,
        "predicate": {
            "program": {"id": r.program_id("MockMed referral", "2" * 64), "version_sha256": "2" * 64},
            "started_hour": "2026-11-20T23:00:00Z",
            "outcome": outcome,
            "reason_code": "verified" if outcome == "VERIFIED" else "halted",
            "steps": {"total": 5, "ok": 5 if outcome == "VERIFIED" else 4},
            "lines": lines,
            "checks": {
                "identity": {"required": 5, "confirmed": 5},
                "postconditions": {"required": 3, "confirmed": 3},
                "effects": {"required": 2, "confirmed": tally["confirmed"]},
                "authorization": {"required": 0, "confirmed": 0},
                "lines_confirmed": tally["confirmed"],
                "lines_refuted": tally["refuted"],
                "lines_not_checked": tally["not_checked"],
            },
            "model_calls": 0,
            "disclosure": {
                "version": r.PUBLIC_DISCLOSURE_VERSION,
                "commitments": commitments or {},
            },
        },
    }


def _tamper(envelope: dict) -> dict:
    payload = base64.b64decode(envelope["payload"])
    changed = payload.replace(b'"outcome":"STOPPED"', b'"outcome":"VERIFIED"', 1)
    if changed == payload:
        changed = payload.replace(b'"model_calls":0', b'"model_calls":1', 1)
    out = copy.deepcopy(envelope)
    out["payload"] = base64.b64encode(changed).decode()
    return out


def build() -> dict[str, dict]:
    values = {
        "program_name": "MockMed referral",
        "flow_version": "3.5.0",
        "github_login": "example-user",
        "run_id": "run-20261120-2300",
    }
    commitments, openings = r.make_openings(values, salt=_salts())
    full = statement("VERIFIED", commitments)
    env = r.sign_statement(full, [signer("this_computer")])
    private = r.private_openings(env, openings)
    stopped = r.sign_statement(statement("STOPPED"), [signer("this_computer")])
    vectors: dict[str, dict] = {}

    def add(name, description, document, expected, openings=None):
        vectors[name] = {
            "description": description,
            "registry": "registry.json",
            "document": document,
            **({"openings": openings} if openings is not None else {}),
            "expected": expected,
        }

    ok_local = {
        "ok": True,
        "reason": None,
        "signer_lines": ["Signed by this computer"],
        "demo": False,
    }
    add("valid", "A run signed by this computer, with its private openings.", env,
        {**ok_local, "outcome": "VERIFIED", "disclosed": values}, private)
    add("valid-stopped", "A stopped run gets a receipt too; its outcome stays STOPPED.",
        stopped, {**ok_local, "outcome": "STOPPED", "disclosed": {}})
    add("tampered", "The stopped run's payload edited to say VERIFIED after signing.",
        _tamper(stopped), {"ok": False, "reason": "bad_signature",
                           "signer_lines": [r.refusal_line("bad_signature")]})
    add("unknown-signer", "Signed by a key the registry doesn't pin.",
        r.sign_statement(statement("VERIFIED"), [signer("stranger")]),
        {"ok": False, "reason": "unknown_signer", "signer_lines": [r.UNKNOWN_SIGNER_LINE]})
    add("unknown-signer-beside-valid", "A pinned signature plus an unpinned one: refused.",
        r.sign_statement(statement("VERIFIED"), [signer("this_computer"), signer("stranger")]),
        {"ok": False, "reason": "unknown_signer", "signer_lines": [r.UNKNOWN_SIGNER_LINE]})
    add("demo-key", "Signed only by the demo key: verifies, always marked demo.",
        r.sign_statement(statement("VERIFIED"), [signer("demo")]),
        {"ok": True, "reason": None, "outcome": "VERIFIED", "demo": True,
         "signer_lines": ["Demo key: checks only in this demo"], "disclosed": {}})
    add("demo-beside-real", "A demo key next to a real key: refused.",
        r.sign_statement(statement("VERIFIED"), [signer("this_computer"), signer("demo")]),
        {"ok": False, "reason": "mixed_demo", "signer_lines": [r.refusal_line("mixed_demo")]})
    add("customer-key", "Signed by the organization's own key.",
        r.sign_statement(statement("VERIFIED"), [signer("customer_key")]),
        {"ok": True, "reason": None, "outcome": "VERIFIED", "demo": False,
         "signer_lines": ["Signed by Example Clinic's key"], "disclosed": {}})
    counter = r.add_signature(env, *signer("openadapt_cloud"))
    add("cloud-countersign", "This computer's receipt, countersigned by Cloud in the same envelope.",
        counter, {"ok": True, "reason": None, "outcome": "VERIFIED", "demo": False,
                  "signer_lines": ["Signed by this computer", "Countersigned by OpenAdapt Cloud"],
                  "disclosed": {}})
    card = r.public_card(counter, openings, reveal=["program_name", "flow_version"])
    add("public-redaction", "The public card: the same signed envelope, two allow-listed openings.",
        card, {"ok": True, "reason": None, "outcome": "VERIFIED", "demo": False,
               "signer_lines": ["Signed by this computer", "Countersigned by OpenAdapt Cloud"],
               "disclosed": {"program_name": "MockMed referral", "flow_version": "3.5.0"}})
    leaky = copy.deepcopy(card)
    leaky["openings"]["run_id"] = openings["run_id"]
    add("public-redaction-not-allowed", "A card that also opens run_id, which isn't allow-listed.",
        leaky, {"ok": False, "reason": "disclosure_not_allowed",
                "signer_lines": [r.refusal_line("disclosure_not_allowed")]})
    wrong = copy.deepcopy(card)
    wrong["openings"]["program_name"]["value"] = "Another program"
    add("public-redaction-mismatch", "A card whose opened value doesn't match its commitment.",
        wrong, {"ok": False, "reason": "opening_mismatch",
                "signer_lines": [r.refusal_line("opening_mismatch")]})
    blob = copy.deepcopy(card)
    blob["openings"]["program_name"]["value"] = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    add("embedded-image-in-card", "A card that tries to carry a screenshot: refused.",
        blob, {"ok": False, "reason": "embedded_content",
               "signer_lines": [r.refusal_line("embedded_content")]})
    # A statement carrying a screenshot, signed anyway (bypassing the builder).
    bad = statement("VERIFIED")
    bad["predicate"]["reason_code"] = "iVBORw0KGgo" + "A" * 120
    payload = r.canonical_json(bad).encode()
    raw_env = {"payloadType": r.PAYLOAD_TYPE, "payload": base64.b64encode(payload).decode(),
               "signatures": [{"keyid": IDS["this_computer"],
                               "sig": base64.b64encode(KEYS["this_computer"].sign(r.pae(r.PAYLOAD_TYPE, payload))).decode()}]}
    add("embedded-image-in-record", "A signed record whose payload carries base64 image bytes: refused.",
        raw_env, {"ok": False, "reason": "embedded_content",
                  "signer_lines": [r.refusal_line("embedded_content")]})
    scoped = statement("VERIFIED")
    scoped["predicate"]["evidence_scope"] = {
        "schema": "openadapt.evidence-scope/v1",
        "check_level": "separate_session",
        "word": "VERIFIED",
        "basis": "separate_session",
        "wire": {"channel": "none", "protocols_parsed": []},
        "not_covered": [
            "server_side_async_effects",
            "outbound_effects",
            "changes_after_read_back",
            "read_back_time",
        ],
    }
    add("valid-evidence-scope",
        "A run that states what its evidence covered: a separate-session read, VERIFIED with its basis.",
        r.sign_statement(scoped, [signer("this_computer")]),
        {**ok_local, "outcome": "VERIFIED", "disclosed": {}})
    screen = copy.deepcopy(scoped)
    screen["predicate"]["evidence_scope"].update(
        {"check_level": "same_screen", "basis": "post_save_screen"})
    for line in screen["predicate"]["lines"]:
        line.update(strength="same_screen", not_checked=[])
    unread = copy.deepcopy(screen)
    unread["predicate"]["lines"][1]["not_checked"] = ["field_values"]
    unchecked = copy.deepcopy(screen)
    unchecked["predicate"]["lines"][1].update(check="not_checked", strength="none", not_checked=["uncertain"])
    unchecked["predicate"]["checks"].update(lines_confirmed=1, lines_not_checked=1,
                                            effects={"required": 2, "confirmed": 1})
    add("evidence-scope-screen-with-unchecked-write",
        "A VERIFIED post_save_screen record with a write it did not check: refused.",
        _signed_raw(unchecked), {"ok": False, "reason": "inconsistent",
                                 "signer_lines": [r.refusal_line("inconsistent")]})
    add("evidence-scope-screen-with-unread-fields",
        "A VERIFIED post_save_screen record whose own line says a field value went unchecked: refused.",
        _signed_raw(unread), {"ok": False, "reason": "inconsistent",
                              "signer_lines": [r.refusal_line("inconsistent")]})
    add("valid-evidence-scope-post-save-screen",
        "A run checked the way a careful person checks: after the save the form closed, no error "
        "showed and every value was read on the screen. VERIFIED with basis post_save_screen.",
        r.sign_statement(screen, [signer("this_computer")]),
        {**ok_local, "outcome": "VERIFIED", "disclosed": {}})
    older = statement("UNKNOWN")
    older["predicate"]["evidence_scope"] = copy.deepcopy(scoped["predicate"]["evidence_scope"])
    older["predicate"]["evidence_scope"].update({"check_level": "same_screen", "word": "SHOWN"})
    del older["predicate"]["evidence_scope"]["basis"]
    add("older-evidence-scope-shown",
        "An older receipt whose evidence scope says SHOWN (the acting screen re-read, no basis) "
        "on an UNKNOWN run: still verifies; tools label the word as the older format.",
        _signed_raw(older),
        {**ok_local, "outcome": "UNKNOWN", "disclosed": {}})
    shown = copy.deepcopy(scoped)
    shown["predicate"]["evidence_scope"].update(
        {"check_level": "same_screen", "word": "SHOWN"})
    del shown["predicate"]["evidence_scope"]["basis"]
    payload = r.canonical_json(shown).encode()
    shown_env = {"payloadType": r.PAYLOAD_TYPE, "payload": base64.b64encode(payload).decode(),
                 "signatures": [{"keyid": IDS["this_computer"],
                                 "sig": base64.b64encode(KEYS["this_computer"].sign(r.pae(r.PAYLOAD_TYPE, payload))).decode()}]}
    add("evidence-scope-disagrees",
        "A VERIFIED record whose evidence scope says only SHOWN (the acting screen): refused.",
        shown_env, {"ok": False, "reason": "inconsistent",
                    "signer_lines": [r.refusal_line("inconsistent")]})
    other = statement("VERIFIED")
    other["predicateType"] = "https://openadapt.ai/record/run/v9"
    payload = r.canonical_json(other).encode()
    unknown_schema = {"payloadType": r.PAYLOAD_TYPE, "payload": base64.b64encode(payload).decode(),
                      "signatures": [{"keyid": IDS["this_computer"],
                                      "sig": base64.b64encode(KEYS["this_computer"].sign(r.pae(r.PAYLOAD_TYPE, payload))).decode()}]}
    add("unknown-schema", "A correctly signed statement of a predicate type this verifier doesn't know.",
        unknown_schema, {"ok": False, "reason": "unknown_schema",
                         "signer_lines": [r.refusal_line("unknown_schema")]})
    _confirmation_vectors(add)
    _handoff_vectors(vectors)
    _canonical_vectors(vectors)
    _chain_vectors(vectors)
    _evidence_scope_shape_vectors(add, scoped)
    _job_binding_vectors(add)
    return vectors


def _signed_raw(statement_: dict) -> dict:
    """An envelope signed by this computer's test key, bypassing the builder."""
    payload = r.canonical_json(statement_).encode()
    sig = KEYS["this_computer"].sign(r.pae(r.PAYLOAD_TYPE, payload))
    return {"payloadType": r.PAYLOAD_TYPE, "payload": base64.b64encode(payload).decode(),
            "signatures": [{"keyid": IDS["this_computer"], "sig": base64.b64encode(sig).decode()}]}


def _evidence_scope_shape_vectors(add, scoped: dict) -> None:
    """An evidence scope with a null or missing field, signed anyway: malformed.

    The Python verifier refuses each because its payload is not the canonical
    form (the canonical block leaves optional fields out and always lists
    wire.protocols_parsed); a verifier without a round trip must refuse them too.
    """

    refused = {"ok": False, "reason": "malformed", "signer_lines": [r.refusal_line("malformed")]}

    def variant(edit, outcome_scope=None):
        s = copy.deepcopy(outcome_scope or scoped)
        edit(s["predicate"])
        return _signed_raw(s)

    add("evidence-scope-null", "An evidence_scope of null: refused, never read as absent.",
        variant(lambda p: p.update(evidence_scope=None)), refused)
    add("evidence-scope-null-read-back-at", "A VERIFIED evidence scope with read_back_at set to null: refused.",
        variant(lambda p: p["evidence_scope"].update(read_back_at=None)), refused)
    add("evidence-scope-null-recheck-window", "A VERIFIED evidence scope with recheck_window_s set to null: refused.",
        variant(lambda p: p["evidence_scope"].update(recheck_window_s=None)), refused)
    shown = statement("STOPPED")
    shown["predicate"]["evidence_scope"] = copy.deepcopy(scoped["predicate"]["evidence_scope"])
    shown["predicate"]["evidence_scope"].update(check_level="same_screen", word="SHOWN")
    del shown["predicate"]["evidence_scope"]["basis"]
    add("evidence-scope-null-basis", "A SHOWN evidence scope with basis set to null: refused.",
        variant(lambda p: p["evidence_scope"].update(basis=None), shown), refused)
    add("evidence-scope-protocols-null", "An evidence scope with wire.protocols_parsed set to null: refused.",
        variant(lambda p: p["evidence_scope"]["wire"].update(protocols_parsed=None)), refused)
    add("evidence-scope-protocols-missing", "An evidence scope whose wire leaves out protocols_parsed: refused.",
        variant(lambda p: p["evidence_scope"]["wire"].pop("protocols_parsed")), refused)


#: Two jobs from unrelated kinds of work.
JOBS = {
    "intake": j.JobSpecification(
        job_id="intake-registration",
        title="Register an intake form",
        required_outcomes=("One new record holds every value on the form.",),
        prohibited_changes=("No existing record changes.",),
        approval_policy="A person approves each item.",
        stop_rules=("A matching record already exists.",),
        minimum_check="fresh_session_reopen",
        deadline_hours=24,
    ),
    "purchase-order": j.JobSpecification(
        job_id="purchase-order-entry",
        title="Enter a purchase order",
        required_outcomes=(
            "One order holds every line on the request.",
            "The order total matches the request: caf\u00e9 supplies, \u20ac.",
        ),
        approval_policy="A person approves orders that fail a check.",
        minimum_check="post_save_screen",
    ),
}


def job_binding(job: str = "intake", worker: str = "compiled_replay", attempt: int = 1) -> dict:
    return j.JobBinding(
        job_digest=j.compute_job_digest(JOBS[job]),
        obligation_id=f"{job}-item-0001",
        attempt_id=f"{job}-item-0001-attempt-{attempt}",
        worker_kind=worker,
    ).wire_dict()


def _job_binding_vectors(add) -> None:
    """A receipt bound to a job, one edited after signing, and signed bad ones."""
    bound = statement("VERIFIED")
    bound["predicate"]["job_binding"] = job_binding()
    env = r.sign_statement(bound, [signer("this_computer")])
    ok = {"ok": True, "reason": None, "outcome": "VERIFIED", "demo": False,
          "signer_lines": ["Signed by this computer"], "disclosed": {}}
    add("valid-job-binding", "A run bound to its job, work item and attempt.",
        env, {**ok, "job_binding": job_binding()})
    salted = copy.deepcopy(bound)
    salted["predicate"]["job_binding"]["salted_job_digest"] = j.compute_salted_job_digest(
        job_binding()["job_digest"], "vector salt")
    add("valid-job-binding-salted", "A job binding that also carries a salted job digest.",
        r.sign_statement(salted, [signer("this_computer")]),
        {**ok, "job_binding": salted["predicate"]["job_binding"]})

    def edited(old: bytes, new: bytes) -> dict:
        payload = base64.b64decode(env["payload"])
        assert payload.count(old) == 1
        return dict(env, payload=base64.b64encode(payload.replace(old, new)).decode())

    tampered = {"ok": False, "reason": "bad_signature",
                "signer_lines": [r.refusal_line("bad_signature")]}
    add("tampered-job-binding", "The work item's id edited after signing: refused.",
        edited(b'"obligation_id":"intake-item-0001"', b'"obligation_id":"intake-item-0002"'),
        tampered)
    add("tampered-job-binding-digest", "The job digest swapped for another job's after signing: refused.",
        edited(job_binding()["job_digest"].encode(), job_binding("purchase-order")["job_digest"].encode()),
        tampered)

    refused = {"ok": False, "reason": "malformed", "signer_lines": [r.refusal_line("malformed")]}

    def bad(name, description, **change):
        s = copy.deepcopy(bound)
        s["predicate"]["job_binding"].update(change)
        add(name, description, _signed_raw(s), refused)

    bad("invalid-job-binding", "A signed job binding whose digest has no sha256: prefix: refused.",
        job_digest="a" * 64)
    bad("invalid-job-binding-unknown-key", "A signed job binding with a field the schema doesn't know: refused.",
        worker_name="agent-7")
    bad("invalid-job-binding-worker", "A signed job binding with an unknown worker kind: refused.",
        worker_kind="robot")
    bad("invalid-job-binding-empty-obligation", "A signed job binding with an empty work item id: refused.",
        obligation_id="")
    bad("invalid-job-binding-empty-attempt", "A signed job binding with an empty attempt id: refused.",
        attempt_id="")
    bad("invalid-job-binding-free-text", "A signed job binding whose work item id is free text: refused.",
        obligation_id="Jane Doe 1980-01-01")
    bad("invalid-job-binding-null-salted", "A salted_job_digest of null: refused, never read as absent.",
        salted_job_digest=None)
    null = statement("VERIFIED")
    null["predicate"]["job_binding"] = None
    add("invalid-job-binding-null", "A job_binding of null: refused, never read as absent.",
        _signed_raw(null), refused)


def _write_job_spec_cases() -> None:
    """Job digest cases, beside the receipt vectors (``../job-spec-v1``)."""
    out = HERE.parent / "job-spec-v1"
    out.mkdir(exist_ok=True)
    (out / "cases.json").write_text(json.dumps(job_spec_cases(), indent=2, sort_keys=True) + "\n")


def job_spec_cases() -> dict:
    return {
        "description": "Job specifications and the digests every implementation computes.",
        "cases": [
            {
                "name": name,
                "spec": spec.model_dump(mode="json"),
                "canonical": r.jcs(spec.model_dump(mode="json")),
                "job_digest": j.compute_job_digest(spec),
                "salt": "vector salt",
                "salted_job_digest": j.compute_salted_job_digest(j.compute_job_digest(spec), "vector salt"),
            }
            for name, spec in JOBS.items()
        ],
    }


def _chain_vectors(vectors) -> None:
    """Follow-up chains: an original receipt sent, then acknowledged, then recorded."""
    sent, sent_openings = _confirmed("sent")
    original = r.sign_statement(sent, [signer("this_computer")])

    def update(state, sequence, of=original, by="this_computer"):
        st, _ = _confirmed(state, salt=_salts())
        confirmations = st["predicate"]["confirmations"]
        return r.sign_statement(
            r.follow_up_statement(of, sequence, confirmations), [signer(by)]
        )

    ack, recorded = update("acknowledged", 1), update("recorded_as_intended", 2)
    ok_lines = [
        "Sent to the other party, not confirmed",
        "Update 1: Acknowledged by the other party",
        "Update 2: Confirmed in the other party's system",
    ]

    def put(name, description, updates, expected):
        vectors[name] = {
            "description": description,
            "registry": "registry.json",
            "chain": {"original": original, "updates": updates},
            "expected": expected,
        }

    put("chain-valid", "An original receipt and two follow-ups, in order.",
        [ack, recorded], {"ok": True, "reason": None, "lines": ok_lines})
    another = _confirmed("sent")[0]
    another["predicate"]["model_calls"] = 1  # a different receipt
    other = r.sign_statement(another, [signer("this_computer")])
    put("chain-wrong-original", "A follow-up that names another receipt's payload.",
        [update("acknowledged", 1, of=other)], {"ok": False, "reason": "wrong_original", "lines": []})
    put("chain-out-of-sequence", "Two follow-ups whose sequence numbers skip.",
        [ack, update("recorded_as_intended", 3)], {"ok": False, "reason": "out_of_sequence", "lines": []})
    put("chain-different-signer", "A follow-up signed by another registered key, not the original's.",
        [update("acknowledged", 1, by="customer_key")], {"ok": False, "reason": "different_signer", "lines": []})
    payload = base64.b64decode(recorded["payload"]).replace(
        b'"state":"recorded_as_intended"', b'"state":"recorded_differently"', 1
    )
    put("chain-tampered", "The second follow-up edited after signing.",
        [ack, dict(recorded, payload=base64.b64encode(payload).decode())],
        {"ok": False, "reason": "update_refused", "lines": []})
    empty = r.follow_up_statement(original, 1, [])
    raw = r.canonical_json(empty).encode()
    unsigned_rules = {
        "payloadType": r.PAYLOAD_TYPE,
        "payload": base64.b64encode(raw).decode(),
        "signatures": [{"keyid": IDS["this_computer"], "sig": base64.b64encode(KEYS["this_computer"].sign(r.pae(r.PAYLOAD_TYPE, raw))).decode()}],
    }
    put("chain-empty", "A signed follow-up that carries no confirmation: refused.",
        [unsigned_rules], {"ok": False, "reason": "update_refused", "lines": []})


#: A synthetic report with floats, nesting, unicode and unsorted keys.
REPORT = {
    "run_id": "run-1",
    "execution_outcome": "VERIFIED",
    "est_model_cost_usd": 0.0,
    "total_ms": 20303.5,
    "ratio": 1e-7,
    "big": 1e21,
    "zeta": [3, 2.5, None, True],
    "note": "caf\u00e9 \u2014 line\nnext",
    "alpha": {"b": 1, "a": -0.5},
}

JCS_CASES = [
    0.0, 1.0, -0.5, 4.5, 1e-7, 1e-6, 1e20, 1e21, 123.456, 2**53 - 1,
    "caf\u00e9\n\t\"q\"", {"b": [1, {"d": 0.1, "c": None}], "a": "x"},
    {"\u20ac": 1, "\U0001f600": 2, "z": 3},
    {"\uffff": 1, "\U0001f600": 2},
]


def _canonical_vectors(vectors) -> None:
    file_bytes = (json.dumps(REPORT, indent=2) + "\n").encode()
    st = statement("STOPPED")
    st["subject"] = [
        {"name": "report.json", "digest": {"sha256": hashlib.sha256(file_bytes).hexdigest()}},
        {"name": "report.canonical", "digest": {"sha256": r.report_canonical_sha256(REPORT)}},
    ]
    vectors["report-canonical"] = {
        "description": (
            "A receipt naming both report digests: the file's bytes (report.json) "
            "and the RFC 8785 canonical JSON (report.canonical)."
        ),
        "registry": "registry.json",
        "document": r.sign_statement(st, [signer("this_computer")]),
        "report": REPORT,
        "report_file": base64.b64encode(file_bytes).decode(),
        "expected": {
            "ok": True,
            "reason": None,
            "outcome": "STOPPED",
            "demo": False,
            "signer_lines": ["Signed by this computer"],
            "disclosed": {},
            "report_canonical": r.jcs(REPORT),
            "report_canonical_sha256": r.report_canonical_sha256(REPORT),
            "file_matches": "report.json",
            "canonical_matches": "report.canonical",
        },
    }
    vectors["jcs"] = {
        "description": "RFC 8785 canonical JSON cases (input as JSON, expected canonical text).",
        "cases": [{"input": c, "canonical": r.jcs(c)} for c in JCS_CASES],
    }


HANDOFF = b'{"referral":"synthetic","status":"sent"}'


def _handoff_vectors(vectors) -> None:
    def put(name, description, document, expected, openings=None, received=None):
        vectors[name] = {
            "description": description,
            "registry": "registry.json",
            "document": document,
            **({"openings": openings} if openings is not None else {}),
            **({"received": base64.b64encode(received).decode()} if received is not None else {}),
            "expected": expected,
        }

    values = {
        "approval.principal": "person:pr-" + "cd" * 8,
        "approval.scope": hashlib.sha256(b"synthetic approval scope").hexdigest(),
        "approval.approved_at": "2026-11-20T23:30:00Z",
    }
    commitments, openings = r.make_openings(values, salt=_salts())
    st = statement("VERIFIED")
    st["subject"].append(
        {
            "name": "payload",
            "digest": {"sha256": hashlib.sha256(HANDOFF).hexdigest()},
            "media_type": "application/json",
        }
    )
    st["predicate"]["approval"] = {
        "mode": "each_item",
        "approver_kind": "person",
        "commitments": {k.split(".", 1)[1]: v for k, v in commitments.items()},
    }
    env = r.sign_statement(st, [signer("this_computer")])
    ok = {
        "ok": True,
        "reason": None,
        "outcome": "VERIFIED",
        "demo": False,
        "signer_lines": ["Signed by this computer"],
        "approval_line": "Approved by a person: each item",
    }
    put("payload-bound", "A handoff receipt bound to the bytes the receiver got, with a person's approval.",
        env, {**ok, "payload_bound": True, "disclosed": {k: v["value"] for k, v in openings.items()}},
        r.private_openings(env, openings), HANDOFF)
    put("payload-mismatch", "The receiver got different bytes from the payload the receipt signed.",
        env, {"ok": False, "reason": "payload_mismatch", "signer_lines": [r.refusal_line("payload_mismatch")]},
        None, HANDOFF.replace(b"sent", b"done"))
    plain = r.sign_statement(statement("VERIFIED"), [signer("this_computer")])
    put("payload-missing", "Handed-off bytes checked against a receipt that names no payload.",
        plain, {"ok": False, "reason": "payload_not_bound", "signer_lines": [r.refusal_line("payload_not_bound")]},
        None, HANDOFF)
    put("approval-public-card", "The public card of an approved handoff: the mode and approver kind show; who, what and when stay committed.",
        r.public_card(env, openings, reveal=[]), {**ok, "disclosed": {}})
    put("approval-none", "A receipt with no approval block says so.",
        plain, {**ok, "approval_line": "No approval recorded", "disclosed": {}})
    gate = statement("VERIFIED")
    gate["predicate"]["approval"] = {"mode": "not_gated", "approver_kind": "none", "commitments": {}}
    put("approval-not-gated", "A run started from the customer's own software, recorded as not gated.",
        r.sign_statement(gate, [signer("this_computer")]),
        {**ok, "approval_line": "Not gated: no approval was required for these writes", "disclosed": {}})


_STATES = {
    "recorded_as_intended": ("portal_read_back", "read_back", 0),
    "recorded_differently": ("api", "read_back", 1),
    "acknowledged": ("acknowledgment_message", "acknowledgment", 0),
    "sent": ("acknowledgment_message", "none", 0),
}


def _confirmed(state: str, reason=None, salt=None):
    """A VERIFIED statement whose step-4 write has one counterparty confirmation."""
    method, strength, differing = _STATES[state]
    field = "dob:" + hashlib.sha256(b"synthetic field value").hexdigest()
    values = {
        "confirmations.0.counterparty": "ehr:cp-" + "ab" * 8,
        "confirmations.0.observed_at": "2026-11-20T23:41:07Z",
        "confirmations.0.field.0": field + (":differs" if differing else ""),
    }
    if reason is not None:
        values["confirmations.0.reason"] = reason
    commitments, openings = r.make_openings(values, salt=salt or _salts())
    st = statement("VERIFIED")
    st["predicate"]["confirmations"] = [
        {
            "kind": "counterparty_confirmation",
            "for_step": 4,
            "system_kind": "ehr",
            "read_method": method,
            "state": state,
            "strength": strength,
            "differing_count": differing,
            "commitments": {k.split(".", 2)[2]: v for k, v in commitments.items()},
        }
    ]
    return st, openings


def _confirmation_vectors(add) -> None:
    lines = {
        "recorded_as_intended": "Confirmed in the other party's system at 2026-11-20T23:41:07Z",
        "recorded_differently": "Recorded differently in the other party's system at 2026-11-20T23:41:07Z: 1 field differs",
        "acknowledged": "Acknowledged by the other party at 2026-11-20T23:41:07Z",
        "sent": "Sent to the other party at 2026-11-20T23:41:07Z, not confirmed",
    }
    for state, line in lines.items():
        st, openings = _confirmed(state)
        env = r.sign_statement(st, [signer("this_computer")])
        add(
            f"confirmation-{state.replace('_', '-')}",
            f"A counterparty confirmation in state {state}, with its private openings.",
            env,
            {
                "ok": True,
                "reason": None,
                "outcome": "VERIFIED",
                "demo": False,
                "signer_lines": ["Signed by this computer"],
                "confirmation_lines": [line],
                "independent": [_STATES[state][0] in r.INDEPENDENT_READS],
                "disclosed": {k: v["value"] for k, v in openings.items()},
            },
            r.private_openings(env, openings),
        )
    st, openings = _confirmed("recorded_as_intended")
    env = r.sign_statement(st, [signer("this_computer")])
    payload = base64.b64decode(env["payload"]).replace(
        b'"state":"recorded_as_intended"', b'"state":"recorded_differently"', 1
    )
    tampered = dict(env, payload=base64.b64encode(payload).decode())
    add(
        "confirmation-tampered",
        "A confirmation's state edited after signing.",
        tampered,
        {"ok": False, "reason": "bad_signature", "signer_lines": [r.refusal_line("bad_signature")]},
    )
    card = r.public_card(env, {}, reveal=[])
    add(
        "confirmation-public-redaction",
        "The public card of a confirmed receipt: state and strength show; the counterparty, time, fields and reason stay committed.",
        card,
        {
            "ok": True,
            "reason": None,
            "outcome": "VERIFIED",
            "demo": False,
            "signer_lines": ["Signed by this computer"],
            "confirmation_lines": ["Confirmed in the other party's system"],
            "independent": [True],
            "disclosed": {},
        },
    )
    leaky = copy.deepcopy(card)
    leaky["openings"]["confirmations.0.counterparty"] = openings["confirmations.0.counterparty"]
    add(
        "confirmation-public-not-allowed",
        "A card that opens the counterparty, which isn't on the allow-list.",
        leaky,
        {"ok": False, "reason": "disclosure_not_allowed", "signer_lines": [r.refusal_line("disclosure_not_allowed")]},
    )
    st, openings = _confirmed("sent", reason="no_answer_by_deadline")
    env = r.sign_statement(st, [signer("this_computer")])
    add(
        "confirmation-reason-no-answer",
        "A sent handoff with reason no_answer_by_deadline (committed; shown only from the private openings).",
        env,
        {
            "ok": True,
            "reason": None,
            "outcome": "VERIFIED",
            "demo": False,
            "signer_lines": ["Signed by this computer"],
            "confirmation_lines": ["Sent to the other party at 2026-11-20T23:41:07Z, not confirmed"],
            "independent": [False],
            "disclosed": {k: v["value"] for k, v in openings.items()},
        },
        r.private_openings(env, openings),
    )
    st, openings = _confirmed("recorded_as_intended", reason="receiver_unreachable")
    env = r.sign_statement(st, [signer("this_computer")])
    add(
        "confirmation-reason-inconsistent",
        "recorded_as_intended with reason receiver_unreachable: refused when the openings are read.",
        env,
        {"ok": False, "reason": "inconsistent", "signer_lines": [r.refusal_line("inconsistent")]},
        r.private_openings(env, openings),
    )


def main() -> None:
    (HERE / "registry.json").write_text(json.dumps(REGISTRY, indent=2, sort_keys=True) + "\n")
    unknown_role = copy.deepcopy(REGISTRY)
    unknown_role["keys"][0]["role"] = "notary"
    (HERE / "registry-unknown-role.json").write_text(
        json.dumps(unknown_role, indent=2, sort_keys=True) + "\n"
    )
    _write_job_spec_cases()
    for name, vector in build().items():
        (HERE / f"{name}.json").write_text(json.dumps(vector, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
