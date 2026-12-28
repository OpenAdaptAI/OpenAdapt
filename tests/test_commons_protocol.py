"""Run with python -m pytest -q tests/test_commons_protocol.py."""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import commons_protocol as cp  # noqa: E402

KEY = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
OTHER_KEY = Ed25519PrivateKey.from_private_bytes(bytes(range(1, 33)))
PUB = cp.public_key_hex(KEY)
JUDGE_V1 = cp.content_digest("judge v1")
JUDGE_V2 = cp.content_digest("judge v2")
HUMAN = cp.content_digest("reviewer 1")


def episode(amount: int = 450, **changes) -> cp.Episode:
    values = {
        "instruction": "Set Cloud Storage to 450.",
        "start_state": {"Cloud Storage": 300, "Bandwidth": 220},
        "end_state": {"Cloud Storage": amount, "Bandwidth": 220},
        "environment_image": "calc@sha256:" + "a" * 64,
        "trajectory": [{"step_id": 1, "source": "agent", "message": "type 450"}],
        "reopen_evidence": {"process": 2, "Cloud Storage": amount},
    }
    return cp.Episode(**{**values, **changes})


def judge(ep: cp.Episode, verdict: str = "right", **changes) -> cp.Judgment:
    values = {
        "judge_digest": JUDGE_V1,
        "judge_kind": "code",
        "score": 1.0 if verdict == "right" else 0.0,
        "evidence": {"cell": "C4", "note": "caf\u00e9"},
        "uncertainty": 0.0,
        "timestamp_utc": "2026-12-28T15:00:00Z",
    }
    return cp.Judgment(ep.episode_digest, verdict=verdict, **{**values, **changes})


# --- Episode ---------------------------------------------------------------


def test_episode_digest_is_the_documented_sha256_and_ignores_key_order():
    ep = episode()
    swapped = episode(start_state={"Bandwidth": 220, "Cloud Storage": 300})
    assert swapped.episode_digest == ep.episode_digest
    state = b'{"Bandwidth":220,"Cloud Storage":450}'
    assert ep.digests["end_state_digest"] == hashlib.sha256(state).hexdigest()
    body = {"schema_version": "commons.episode/1.0", **ep.digests}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    assert ep.episode_digest == hashlib.sha256(encoded).hexdigest()


@pytest.mark.parametrize(
    "change",
    [
        {"instruction": "Set Cloud Storage to 451."},
        {"start_state": {}},
        {"end_state": {}},
        {"environment_image": "calc@sha256:" + "b" * 64},
        {"trajectory": []},
        {"reopen_evidence": None},
    ],
)
def test_each_field_changes_its_own_digest_and_the_episode_digest(change):
    before, after = episode(), episode(**change)
    (name,) = change
    different = {k for k in before.digests if before.digests[k] != after.digests[k]}
    assert different == {f"{name}_digest"}
    assert before.episode_digest != after.episode_digest


def test_episode_round_trips_and_rejects_edited_content_or_digests():
    data = json.loads(json.dumps(episode().to_dict()))
    assert cp.Episode.from_dict(data) == episode()
    for field, value in [
        ("end_state", {"Cloud Storage": 451}),
        ("start_state_digest", "0" * 64),
        ("episode_digest", "0" * 64),
        ("schema_version", "commons.episode/2.0"),
        ("extra", 1),
    ]:
        with pytest.raises(cp.ProtocolError):
            cp.Episode.from_dict({**data, field: value})


def test_episode_does_not_share_the_callers_objects():
    state = {"rows": [1]}
    ep = episode(end_state=state)
    digest = ep.episode_digest
    state["rows"].append(2)
    ep.to_dict()["end_state"]["rows"].append(3)
    assert ep.episode_digest == digest


@pytest.mark.parametrize(
    "bad", [float("nan"), {1: "a"}, {"a": {2: 3}}, b"bytes", {1, 2}, "\ud800"]
)
def test_values_without_one_canonical_form_are_refused(bad):
    with pytest.raises(cp.ProtocolError):
        episode(end_state=bad)


# --- Judgment --------------------------------------------------------------


def test_judgment_signature_round_trips_and_leaves_the_digest_alone():
    unsigned = judge(episode())
    signed = unsigned.sign(KEY)
    assert signed.public_key_hex == PUB
    assert signed.judgment_digest == unsigned.judgment_digest
    loaded = cp.Judgment.from_dict(json.loads(json.dumps(signed.to_dict())))
    assert loaded == signed
    loaded.verify({PUB})
    assert judge(episode(), score=1) == judge(episode(), score=1.0)
    with pytest.raises(cp.ProtocolError, match="not signed"):
        unsigned.verify({PUB})


@pytest.mark.parametrize(
    "change",
    [
        {"episode_digest": "0" * 64},
        {"judge_digest": JUDGE_V2},
        {"judge_kind": "human"},
        {"verdict": "wrong"},
        {"score": 0.5},
        {"evidence": {}},
        {"uncertainty": 0.1},
        {"timestamp_utc": "2026-12-28T15:00:01Z"},
        {"public_key_hex": cp.public_key_hex(OTHER_KEY)},
    ],
)
def test_changing_any_signed_field_breaks_the_signature(change):
    tampered = replace(judge(episode()).sign(KEY), **change)
    with pytest.raises(cp.ProtocolError, match="Invalid Ed25519"):
        tampered.verify({PUB, cp.public_key_hex(OTHER_KEY)})


def test_a_forger_who_signs_again_with_another_key_is_not_trusted():
    forged = replace(judge(episode()), verdict="wrong").sign(OTHER_KEY)
    forged.check_signature()
    with pytest.raises(cp.ProtocolError, match="not trusted"):
        forged.verify({PUB})


@pytest.mark.parametrize(
    "change",
    [
        {"verdict": "maybe"},
        {"judge_kind": "oracle"},
        {"score": float("inf")},
        {"score": True},
        {"uncertainty": 1.1},
        {"judge_digest": JUDGE_V1.upper()},
        {"judge_digest": JUDGE_V1 + "\n"},
        {"timestamp_utc": "2026-12-28 15:00"},
        {"signature": "0" * 128},
    ],
)
def test_malformed_judgments_are_refused(change):
    values = {"verdict": "right", **change}
    with pytest.raises(cp.ProtocolError):
        judge(episode(), **values)


# --- Challenge -------------------------------------------------------------


def test_disagreement_opens_a_challenge_automatically_and_agreement_does_not():
    ep = episode()
    book = cp.JudgmentBook()
    right = judge(ep)
    assert book.add(right) == []
    assert book.add(right) == []
    assert book.add(judge(ep, judge_digest=JUDGE_V2)) == []
    assert book.add(judge(episode(1), "wrong", judge_digest=JUDGE_V2)) == []

    wrong = judge(ep, "wrong", judge_digest=HUMAN, judge_kind="human")
    opened = book.add(wrong)
    # It disagrees with both earlier judgments.
    assert len(opened) == len(book.challenges) == 2
    data = opened[0].to_dict()
    assert data["schema_version"] == "commons.challenge/1.0"
    assert (data["status"], data["resolution"]) == ("open", None)
    assert data["disagreement_kind"] == "right_vs_wrong"
    recorded = {data["judgment_a"]["verdict"], data["judgment_b"]["verdict"]}
    assert recorded == {"right", "wrong"}


def test_challenge_kinds_and_order_independent_digest():
    ep = episode()
    right, wrong = judge(ep), judge(ep, "wrong", judge_digest=JUDGE_V2)
    unsure = judge(ep, "cant_tell", judge_digest=JUDGE_V2, score=None)
    assert cp.disagreement_kind(right, wrong) == "right_vs_wrong"
    assert cp.disagreement_kind(right, unsure) == "one_cant_tell"
    flipped = judge(ep, "wrong")
    assert cp.disagreement_kind(right, flipped) == "same_judge_changed_verdict"
    assert cp.disagreement_kind(right, judge(ep, score=0.9)) is None
    assert cp.Challenge(right, wrong) == cp.Challenge(wrong, right)
    with pytest.raises(cp.ProtocolError, match="agree"):
        cp.Challenge(right, right)
    with pytest.raises(cp.ProtocolError, match="different episodes"):
        cp.Challenge(right, judge(episode(1), "wrong"))


def test_only_a_third_judge_with_a_decision_can_resolve_a_challenge():
    ep = episode()
    book = cp.JudgmentBook([judge(ep), judge(ep, "wrong", judge_digest=JUDGE_V2)])
    ((challenge_id, challenge),) = book.challenges.items()
    for bad in (
        judge(ep, judge_digest=JUDGE_V2),
        judge(ep, "cant_tell", judge_digest=HUMAN),
        judge(episode(1), judge_digest=HUMAN),
    ):
        with pytest.raises(cp.ProtocolError):
            book.resolve(challenge_id, bad)
    assert book.challenges[challenge_id].status == "open"

    human = judge(ep, judge_digest=HUMAN, judge_kind="human")
    resolved = book.resolve(challenge_id, human)
    assert resolved.status == "resolved" and resolved.challenge_id == challenge_id
    assert resolved.challenge_digest != challenge.challenge_digest
    assert book.challenges[challenge_id] == resolved
    data = json.loads(json.dumps(resolved.to_dict()))
    assert cp.Challenge.from_dict(data) == resolved
    with pytest.raises(cp.ProtocolError):
        cp.Challenge.from_dict({**data, "status": "open"})
    with pytest.raises(cp.ProtocolError, match="already"):
        resolved.resolve(human)


# --- VerdictCache and recompute_judgments ----------------------------------


def test_cache_key_and_hits():
    ep, cache = episode(), cp.VerdictCache()
    signed = judge(ep).sign(KEY)
    cache.put(ep, signed)
    assert cache.key(ep, JUDGE_V1) == (ep.end_state_digest, JUDGE_V1, ep.image_digest)
    assert cache.get(ep, JUDGE_V1) == signed
    assert cache.get(ep, JUDGE_V2) is None
    assert cache.get(episode(451), JUDGE_V1) is None
    assert cache.get(episode(environment_image="other"), JUDGE_V1) is None
    with pytest.raises(cp.ProtocolError, match="different episode"):
        cache.put(episode(451), signed)
    with pytest.raises(cp.ProtocolError, match="different verdict"):
        cache.put(ep, judge(ep, "wrong"))
    assert cache.get(ep, JUDGE_V1) == signed and len(cache) == 1


def test_same_end_state_in_another_task_is_not_a_cache_hit():
    ep, cache = episode(), cp.VerdictCache()
    cache.put(ep, judge(ep))
    for change in ({"instruction": "Set it to 500."}, {"start_state": {}}):
        other = episode(**change)
        assert cache.key(other, JUDGE_V1) == cache.key(ep, JUDGE_V1)
        assert cache.get(other, JUDGE_V1) is None


def test_trajectories_share_a_verdict_but_not_a_signature():
    ep, longer = episode(), episode(trajectory=[{"step_id": 1}, {"step_id": 2}])
    strict = cp.VerdictCache(match_full_episode=True)
    shared = cp.VerdictCache()
    for cache in (strict, shared):
        cache.put(ep, judge(ep).sign(KEY))
    assert strict.get(longer, JUDGE_V1) is None
    found = shared.get(longer, JUDGE_V1)
    assert found.episode_digest == longer.episode_digest
    assert found.verdict == "right" and found.signature is None


def test_recompute_reports_every_changed_verdict_and_reuses_the_cache():
    # The old judge passed anything above 400. The new one wants exactly 450.
    episodes = [episode(n) for n in (300, 449, 450, 451)]
    old = [
        judge(ep, "right" if ep.end_state["Cloud Storage"] > 400 else "wrong")
        for ep in episodes
    ]
    calls = []

    def new_judge(ep):
        amount = ep.end_state["Cloud Storage"]
        calls.append(amount)
        ep.end_state.clear()  # A careless judge must not damage the record.
        verdict = "right" if amount == 450 else "wrong"
        return cp.Judgment(ep_digest[amount], JUDGE_V2, "code", verdict, 1.0)

    ep_digest = {e.end_state["Cloud Storage"]: e.episode_digest for e in episodes}
    cache = cp.VerdictCache()
    kwargs = {"cache": cache, "judge_digest": JUDGE_V2}
    result = cp.recompute_judgments([*episodes, episodes[0]], new_judge, old, **kwargs)
    assert calls == [300, 449, 450, 451]
    assert [(c["episode_digest"], c["new_verdict"]) for c in result.changed] == [
        (ep_digest[449], "wrong"),
        (ep_digest[451], "wrong"),
    ]
    assert result.changed[0]["old_verdict"] == "right"
    assert result.changed[0]["old_judge_digest"] == JUDGE_V1
    # 300 stays wrong, but this judge scored it 1.0 where the old one gave 0.0.
    assert [c["episode_digest"] for c in result.score_changed] == [ep_digest[300]]
    assert (result.unchanged, result.judge_calls, result.cache_hits) == (1, 4, 0)
    assert len(result.challenges) == 2
    assert [e.episode_digest for e in episodes] == list(ep_digest.values())

    again = cp.recompute_judgments(episodes, new_judge, old, **kwargs)
    assert (again.judge_calls, again.cache_hits, len(calls)) == (0, 4, 4)
    assert again.changed == result.changed
    json.dumps(again.to_dict())


def test_recompute_never_hides_crashes_or_missing_records():
    known, fresh, gone = episode(1), episode(2), episode(3)

    def new_judge(ep):
        if ep.end_state["Cloud Storage"] == 1:
            raise RuntimeError("no display")
        return judge(ep, judge_digest=JUDGE_V2)

    result = cp.recompute_judgments(
        [known, fresh], new_judge, map(judge, [known, gone])
    )
    assert result.errors == [
        {"episode_digest": known.episode_digest, "error": "RuntimeError: no display"}
    ]
    assert result.not_judged_before == [fresh.episode_digest]
    assert result.missing_episodes == [gone.episode_digest]
    assert result.unchanged == 0 and result.changed == []
    with pytest.raises(ValueError, match="judge_digest"):
        cp.recompute_judgments([], new_judge, [], cache=cp.VerdictCache())
    with pytest.raises(cp.ProtocolError):
        cp.recompute_judgments([fresh], new_judge, [], judge_digest=JUDGE_V1)
    with pytest.raises(cp.ProtocolError):
        cp.recompute_judgments([fresh], lambda ep: judge(gone), [])


# --- TransparencyLog -------------------------------------------------------


def make_log(size: int) -> cp.TransparencyLog:
    log = cp.TransparencyLog(KEY)
    for n in range(size):
        judgment = judge(episode(n), "wrong")
        log.append(judgment.sign(OTHER_KEY) if n % 2 else judgment)
    return log


@pytest.mark.parametrize("size", [1, 2, 3, 5, 7, 8, 13])
def test_inclusion_proofs_verify_for_every_entry_and_no_other(size):
    log = make_log(size)
    log.verify(PUB)
    for index, judgment in enumerate(log.judgments):
        proof = json.loads(json.dumps(log.prove_inclusion(index)))
        cp.verify_inclusion(judgment, proof, PUB)
        with pytest.raises(cp.ProtocolError):
            cp.verify_inclusion(replace(judgment, verdict="right"), proof, PUB)
        with pytest.raises(cp.ProtocolError):
            cp.verify_inclusion(judgment, proof, cp.public_key_hex(OTHER_KEY))
        for path in ([*proof["audit_path"], "0" * 64], proof["audit_path"][:-1]):
            if path != proof["audit_path"]:
                with pytest.raises(cp.ProtocolError):
                    cp.verify_inclusion(judgment, {**proof, "audit_path": path}, PUB)
        if size > 1:
            moved = {**proof, "leaf_index": (index + 1) % size}
            with pytest.raises(cp.ProtocolError):
                cp.verify_inclusion(judgment, moved, PUB)


def test_merkle_root_matches_a_tree_computed_by_hand():
    log = make_log(3)

    def sha(data):
        return hashlib.sha256(data).digest()

    a, b, c = (sha(b"\0" + cp.canonical_json(j.to_dict())) for j in log.judgments)
    root = sha(b"\1" + sha(b"\1" + a + b) + c)
    assert log.head["root_hash"] == root.hex()


def test_changing_any_single_byte_of_the_log_is_detected():
    data = make_log(2).dumps()
    assert cp.TransparencyLog.loads(data, PUB).dumps() == data
    for i in range(len(data)):
        # Flip the low bit, and the bit that turns "a" into "A".
        for mask in (0x01, 0x20):
            tampered = bytearray(data)
            tampered[i] ^= mask
            with pytest.raises(cp.ProtocolError):
                cp.TransparencyLog.loads(bytes(tampered), PUB)


def test_changing_an_entry_in_memory_is_detected():
    log = make_log(3)
    judgment, head = log._entries[1]
    log._entries[1] = (replace(judgment, score=0.5), head)
    with pytest.raises(cp.ProtocolError):
        log.verify()


def test_reordered_removed_rewritten_and_respelled_logs_are_detected():
    log = make_log(4)
    data, saved = log.dumps(), log.head
    lines = data.splitlines(keepends=True)
    for bad in (
        lines[1] + lines[0] + b"".join(lines[2:]),
        b"".join(lines[1:]),
        lines[0] + b"".join(lines[2:]),
        data[:-1],
        data + b"\n",
        data.replace(b'{"head"', b'{ "head"', 1),
        data.replace("\u00e9".encode(), rb"\u00e9", 1),
    ):
        with pytest.raises(cp.ProtocolError):
            cp.TransparencyLog.loads(bad, PUB)

    # A shorter log is valid by itself. A saved head shows what was removed.
    short = b"".join(lines[:3])
    cp.TransparencyLog.loads(short, PUB)
    with pytest.raises(cp.ProtocolError, match="extend"):
        cp.TransparencyLog.loads(short, PUB, earlier_head=saved)

    # So does a log that its own operator rewrote with the real key.
    rewritten = cp.TransparencyLog(KEY)
    for n in range(5):
        rewritten.append(judge(episode(n), "right"))
    with pytest.raises(cp.ProtocolError, match="extend"):
        rewritten.verify(PUB, earlier_head=saved)

    # Someone without the key can only sign with another one.
    forged = cp.TransparencyLog(OTHER_KEY)
    forged.append(judge(episode()))
    with pytest.raises(cp.ProtocolError):
        cp.TransparencyLog.loads(forged.dumps(), PUB)


def test_loaded_log_can_be_extended_only_with_its_key():
    data, saved = make_log(3).dumps(), make_log(3).head
    with pytest.raises(cp.ProtocolError, match="private key"):
        cp.TransparencyLog.loads(data, PUB).append(judge(episode()))
    with pytest.raises(cp.ProtocolError, match="does not match"):
        cp.TransparencyLog.loads(data, PUB, private_key=OTHER_KEY)
    log = cp.TransparencyLog.loads(data, PUB, private_key=KEY)
    log.append(judge(episode()))
    log.verify(PUB, earlier_head=saved)
    broken = replace(judge(episode()).sign(OTHER_KEY), score=0.25)
    with pytest.raises(cp.ProtocolError):
        log.append(broken)
    assert len(log) == 4
