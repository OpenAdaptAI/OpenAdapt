"""Commons protocol: Episode, Judgment and Challenge records, and a judgment log.

An Episode is what an agent did. A Judgment is one judge's verdict on it. A
Challenge records two Judgments that disagree. Each record is identified by the
SHA-256 of its canonical JSON, so a changed record gets a new digest.

VerdictCache and recompute_judgments re-score stored episodes with a new judge
without running an agent. TransparencyLog is an append-only, signed Merkle log
of Judgments. See commons/PROTOCOL_1000X.md for the guarantees and limits.

Uses the standard library and `cryptography` only.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

EPISODE_SCHEMA = "commons.episode/1.0"
JUDGMENT_SCHEMA = "commons.judgment/1.0"
CHALLENGE_SCHEMA = "commons.challenge/1.0"
HEAD_SCHEMA = "commons.log_head/1.0"
PROOF_SCHEMA = "commons.inclusion_proof/1.0"
RECOMPUTE_SCHEMA = "commons.recompute/1.0"

JUDGE_KINDS = ("code", "vlm", "human")
VERDICTS = ("right", "wrong", "cant_tell")

# A signature made for one kind of record must not verify as another kind.
JUDGMENT_TAG = JUDGMENT_SCHEMA.encode() + b"\0"
HEAD_TAG = HEAD_SCHEMA.encode() + b"\0"
GENESIS = "0" * 64


class ProtocolError(ValueError):
    """A record is malformed, inconsistent, or fails verification."""


# ---------------------------------------------------------------------------
# Canonical JSON, digests and signatures
# ---------------------------------------------------------------------------


def _check_json(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            # json.dumps would turn 1 and "1" into the same key.
            if type(key) is not str:
                raise ProtocolError(f"JSON object keys must be strings, got {key!r}")
            _check_json(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_json(item)


def canonical_json(value: Any) -> bytes:
    """Serialize with sorted keys, no spaces, UTF-8 and no NaN or infinity."""
    try:
        _check_json(value)
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except ProtocolError:
        raise
    except (TypeError, ValueError, RecursionError) as exc:
        raise ProtocolError(f"Not canonical JSON data: {exc}") from exc


def content_digest(value: Any) -> str:
    """SHA-256 of the canonical JSON, as 64 lowercase hex characters."""
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _snapshot(value: Any) -> Any:
    """Copy JSON data so the caller cannot change a record afterwards."""
    return json.loads(canonical_json(value))


def _check_hex(name: str, value: Any, length: int = 64) -> None:
    if type(value) is not str or not re.fullmatch(f"[0-9a-f]{{{length}}}", value):
        raise ProtocolError(f"{name} must be {length} lowercase hex characters")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_timestamp(value: Any) -> None:
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") == value:
            return
    except (TypeError, ValueError):
        pass
    raise ProtocolError("timestamp_utc must look like 2026-12-28T15:04:05Z")


def _check_keys(data: Any, expected: set[str], schema: str) -> None:
    if not isinstance(data, dict) or set(data) != expected:
        raise ProtocolError(f"Expected exactly the fields of {schema}")
    if data["schema_version"] != schema:
        raise ProtocolError(f"Expected schema_version {schema}")


def public_key_hex(private_key: Ed25519PrivateKey) -> str:
    raw = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return raw.hex()


def _check_signature(tag: bytes, body: Any, signature: str, public_key: str) -> None:
    _check_hex("signature", signature, 128)
    _check_hex("public_key_hex", public_key)
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
        key.verify(bytes.fromhex(signature), tag + canonical_json(body))
    except (InvalidSignature, ValueError) as exc:
        raise ProtocolError("Invalid Ed25519 signature") from exc


# ---------------------------------------------------------------------------
# Episode
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Episode:
    """One agent attempt, with everything a judge needs to score it later.

    Every field is JSON data. Put a file in as text or base64, not as a path,
    or its digest will not cover the contents. trajectory is a list of step
    objects. ATIF steps can be stored unchanged. This class does not validate
    them against the ATIF schema.

    reopen_evidence is what a separate process read after the agent finished.
    """

    instruction: str
    start_state: Any
    end_state: Any
    environment_image: Any
    trajectory: Sequence[Mapping[str, Any]]
    reopen_evidence: Any

    def __post_init__(self) -> None:
        if type(self.instruction) is not str or not self.instruction.strip():
            raise ProtocolError("instruction must be non-empty text")
        if not self.environment_image:
            raise ProtocolError("environment_image is required")
        if not isinstance(self.trajectory, (list, tuple)) or not all(
            isinstance(step, dict) for step in self.trajectory
        ):
            raise ProtocolError("trajectory must be a list of step objects")
        for f in fields(self):
            object.__setattr__(self, f.name, _snapshot(getattr(self, f.name)))

    @property
    def digests(self) -> dict[str, str]:
        """One digest per field, so two episodes can be compared part by part."""
        return {
            f"{f.name}_digest": content_digest(getattr(self, f.name))
            for f in fields(self)
        }

    @property
    def end_state_digest(self) -> str:
        return content_digest(self.end_state)

    @property
    def image_digest(self) -> str:
        return content_digest(self.environment_image)

    @property
    def episode_digest(self) -> str:
        return content_digest({"schema_version": EPISODE_SCHEMA, **self.digests})

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": EPISODE_SCHEMA,
            **{f.name: _snapshot(getattr(self, f.name)) for f in fields(self)},
            **self.digests,
            "episode_digest": self.episode_digest,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Episode:
        """Load an episode. Reject it if any stored digest is wrong."""
        names = [f.name for f in fields(cls)]
        expected = {"schema_version", "episode_digest", *names}
        _check_keys(data, expected | {f"{n}_digest" for n in names}, EPISODE_SCHEMA)
        episode = cls(**{n: data[n] for n in names})
        for name, digest in {
            **episode.digests,
            "episode_digest": episode.episode_digest,
        }.items():
            if data[name] != digest:
                raise ProtocolError(f"{name} does not match the content")
        return episode


# ---------------------------------------------------------------------------
# Judgment
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Judgment:
    """One judge's verdict on one episode.

    judge_digest must identify everything that can change the verdict: the
    code or the prompt and model, and any settings. uncertainty runs from 0
    (sure) to 1.
    """

    episode_digest: str
    judge_digest: str
    judge_kind: str
    verdict: str
    score: float | None = None
    evidence: Any = None
    uncertainty: float | None = None
    timestamp_utc: str = field(default_factory=_utc_now)
    signature: str | None = None
    public_key_hex: str | None = None

    def __post_init__(self) -> None:
        _check_hex("episode_digest", self.episode_digest)
        _check_hex("judge_digest", self.judge_digest)
        if self.judge_kind not in JUDGE_KINDS:
            raise ProtocolError(f"judge_kind must be one of {JUDGE_KINDS}")
        if self.verdict not in VERDICTS:
            raise ProtocolError(f"verdict must be one of {VERDICTS}")
        for name in ("score", "uncertainty"):
            value = getattr(self, name)
            if value is None:
                continue
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ProtocolError(f"{name} must be a finite number or None")
            # 1 and 1.0 must give the same digest.
            object.__setattr__(self, name, float(value))
        if self.uncertainty is not None and not 0 <= self.uncertainty <= 1:
            raise ProtocolError("uncertainty must be between 0 and 1")
        _check_timestamp(self.timestamp_utc)
        if (self.signature is None) != (self.public_key_hex is None):
            raise ProtocolError("signature and public_key_hex must come together")
        if self.signature is not None:
            _check_hex("signature", self.signature, 128)
            _check_hex("public_key_hex", self.public_key_hex)
        object.__setattr__(self, "evidence", _snapshot(self.evidence))

    def _content(self) -> dict[str, Any]:
        body = self.to_dict()
        del body["signature"], body["public_key_hex"]
        return body

    @property
    def judgment_digest(self) -> str:
        """Digest of the verdict itself. Signing does not change it."""
        return content_digest(self._content())

    def to_dict(self) -> dict[str, Any]:
        body = {f.name: getattr(self, f.name) for f in fields(self)}
        return {"schema_version": JUDGMENT_SCHEMA, **_snapshot(body)}

    @classmethod
    def from_dict(cls, data: Any) -> Judgment:
        names = {f.name for f in fields(cls)}
        _check_keys(data, names | {"schema_version"}, JUDGMENT_SCHEMA)
        return cls(**{name: data[name] for name in names})

    def sign(self, private_key: Ed25519PrivateKey) -> Judgment:
        key = public_key_hex(private_key)
        body = {**self._content(), "public_key_hex": key}
        signature = private_key.sign(JUDGMENT_TAG + canonical_json(body)).hex()
        return replace(self, signature=signature, public_key_hex=key)

    def check_signature(self) -> None:
        """Check the signature against the key in the record.

        This does not show who signed it. Anyone can sign with a new key. Use
        verify() to check the signer.
        """
        if self.signature is None or self.public_key_hex is None:
            raise ProtocolError("The judgment is not signed")
        body = {**self._content(), "public_key_hex": self.public_key_hex}
        _check_signature(JUDGMENT_TAG, body, self.signature, self.public_key_hex)

    def verify(self, trusted_public_keys: Collection[str]) -> None:
        """Raise ProtocolError unless a trusted key signed this exact record."""
        if isinstance(trusted_public_keys, str):
            raise TypeError("Pass a collection of keys, not one string")
        self.check_signature()
        if self.public_key_hex not in trusted_public_keys:
            raise ProtocolError("The signing key is not trusted")


# ---------------------------------------------------------------------------
# Challenge
# ---------------------------------------------------------------------------


def disagreement_kind(a: Judgment, b: Judgment) -> str | None:
    """Name how two verdicts on one episode differ. None means they agree.

    Scores are not compared, because two judges may use different scales.
    """
    if a.episode_digest != b.episode_digest:
        raise ProtocolError("The judgments are about different episodes")
    if a.verdict == b.verdict:
        return None
    if a.judge_digest == b.judge_digest:
        return "same_judge_changed_verdict"
    if "cant_tell" in (a.verdict, b.verdict):
        return "one_cant_tell"
    return "right_vs_wrong"


@dataclass(frozen=True)
class Challenge:
    """Two judgments that disagree, and the third judgment that settled it."""

    judgment_a: Judgment
    judgment_b: Judgment
    resolution: Judgment | None = None

    def __post_init__(self) -> None:
        if disagreement_kind(self.judgment_a, self.judgment_b) is None:
            raise ProtocolError("The judgments agree")
        # The same pair gives the same challenge in either order.
        a, b = sorted(
            (self.judgment_a, self.judgment_b), key=lambda j: j.judgment_digest
        )
        object.__setattr__(self, "judgment_a", a)
        object.__setattr__(self, "judgment_b", b)
        if self.resolution is None:
            return
        if self.resolution.episode_digest != self.episode_digest:
            raise ProtocolError("The resolution is about a different episode")
        if self.resolution.verdict == "cant_tell":
            raise ProtocolError("cant_tell does not resolve a challenge")
        if self.resolution.judge_digest in (a.judge_digest, b.judge_digest):
            raise ProtocolError("A judge cannot resolve its own challenge")

    @property
    def episode_digest(self) -> str:
        return self.judgment_a.episode_digest

    @property
    def disagreement_kind(self) -> str:
        kind = disagreement_kind(self.judgment_a, self.judgment_b)
        assert kind is not None
        return kind

    @property
    def status(self) -> str:
        return "open" if self.resolution is None else "resolved"

    @property
    def challenge_id(self) -> str:
        """Identifies the disagreement. It stays the same once resolved."""
        return content_digest(
            {
                "schema_version": CHALLENGE_SCHEMA,
                "judgment_digests": [
                    self.judgment_a.judgment_digest,
                    self.judgment_b.judgment_digest,
                ],
            }
        )

    def _content(self) -> dict[str, Any]:
        return {
            "schema_version": CHALLENGE_SCHEMA,
            "challenge_id": self.challenge_id,
            "episode_digest": self.episode_digest,
            "judgment_a": self.judgment_a.to_dict(),
            "judgment_b": self.judgment_b.to_dict(),
            "disagreement_kind": self.disagreement_kind,
            "status": self.status,
            "resolution": self.resolution.to_dict() if self.resolution else None,
        }

    @property
    def challenge_digest(self) -> str:
        """Digest of the whole record, including its status and resolution."""
        return content_digest(self._content())

    def resolve(self, judgment: Judgment) -> Challenge:
        """Return a resolved copy. A different judge must decide right or wrong."""
        if self.resolution is not None:
            raise ProtocolError("The challenge is already resolved")
        return replace(self, resolution=judgment)

    def to_dict(self) -> dict[str, Any]:
        return {**self._content(), "challenge_digest": self.challenge_digest}

    @classmethod
    def from_dict(cls, data: Any) -> Challenge:
        if not isinstance(data, dict):
            raise ProtocolError(f"Expected exactly the fields of {CHALLENGE_SCHEMA}")
        try:
            settled = data["resolution"]
            challenge = cls(
                Judgment.from_dict(data["judgment_a"]),
                Judgment.from_dict(data["judgment_b"]),
                None if settled is None else Judgment.from_dict(settled),
            )
        except KeyError as exc:
            raise ProtocolError(f"Missing field {exc}") from exc
        if canonical_json(challenge.to_dict()) != canonical_json(data):
            raise ProtocolError("The challenge does not match its own judgments")
        return challenge


class JudgmentBook:
    """Collects judgments and opens a Challenge for each disagreement."""

    def __init__(self, judgments: Iterable[Judgment] = ()) -> None:
        self._by_episode: dict[str, dict[str, Judgment]] = {}
        self.challenges: dict[str, Challenge] = {}
        for judgment in judgments:
            self.add(judgment)

    def add(self, judgment: Judgment) -> list[Challenge]:
        """Store a judgment and return the challenges it opened."""
        known = self._by_episode.setdefault(judgment.episode_digest, {})
        if judgment.judgment_digest in known:
            return []
        opened = [
            Challenge(other, judgment)
            for other in known.values()
            if disagreement_kind(other, judgment)
        ]
        known[judgment.judgment_digest] = judgment
        self.challenges.update((c.challenge_id, c) for c in opened)
        return opened

    def judgments(self, episode_digest: str) -> list[Judgment]:
        return list(self._by_episode.get(episode_digest, {}).values())

    def resolve(self, challenge_id: str, judgment: Judgment) -> Challenge:
        """Settle one challenge. The deciding judgment is stored as well."""
        if challenge_id not in self.challenges:
            raise ProtocolError("Unknown challenge")
        resolved = self.challenges[challenge_id].resolve(judgment)
        self.add(judgment)
        self.challenges[challenge_id] = resolved
        return resolved


# ---------------------------------------------------------------------------
# Verdict cache and re-scoring
# ---------------------------------------------------------------------------


class VerdictCache:
    """Verdicts keyed by (end_state_digest, judge_digest, image_digest).

    Every trajectory that led to the same end state shares one verdict. Two
    tasks can end in the same state and need opposite verdicts, so a hit also
    requires the same instruction and start state.

    Set match_full_episode=True if the judge reads the trajectory or the
    reopen evidence. The key covers neither.
    """

    def __init__(self, *, match_full_episode: bool = False) -> None:
        self.match_full_episode = match_full_episode
        self._entries: dict[tuple[str, str, str], dict[str, Judgment]] = {}

    @staticmethod
    def key(episode: Episode, judge_digest: str) -> tuple[str, str, str]:
        _check_hex("judge_digest", judge_digest)
        return episode.end_state_digest, judge_digest, episode.image_digest

    def _context(self, episode: Episode) -> str:
        if self.match_full_episode:
            return episode.episode_digest
        return content_digest([episode.instruction, episode.start_state])

    def get(self, episode: Episode, judge_digest: str) -> Judgment | None:
        entries = self._entries.get(self.key(episode, judge_digest), {})
        found = entries.get(self._context(episode))
        if found is None or found.episode_digest == episode.episode_digest:
            return found
        # The signature covered another episode, so it cannot be carried over.
        return replace(
            found,
            episode_digest=episode.episode_digest,
            signature=None,
            public_key_hex=None,
        )

    def put(self, episode: Episode, judgment: Judgment) -> None:
        if judgment.episode_digest != episode.episode_digest:
            raise ProtocolError("The judgment is about a different episode")
        entries = self._entries.setdefault(self.key(episode, judgment.judge_digest), {})
        known = entries.setdefault(self._context(episode), judgment)
        if known.verdict != judgment.verdict:
            raise ProtocolError("The same judge already gave a different verdict here")

    def __len__(self) -> int:
        return sum(map(len, self._entries.values()))


@dataclass(frozen=True)
class RecomputeResult:
    """What changed when a new judge re-scored stored episodes."""

    judgments: list[Judgment]
    changed: list[dict[str, Any]]
    score_changed: list[dict[str, Any]]
    unchanged: int
    not_judged_before: list[str]
    # Old judgments with no episode to re-score, and judge crashes. Neither is
    # counted as unchanged.
    missing_episodes: list[str]
    errors: list[dict[str, str]]
    judge_calls: int
    cache_hits: int
    challenges: list[Challenge]

    def to_dict(self) -> dict[str, Any]:
        body = {f.name: getattr(self, f.name) for f in fields(self)}
        body["judgments"] = [j.to_dict() for j in self.judgments]
        body["challenges"] = [c.to_dict() for c in self.challenges]
        return {"schema_version": RECOMPUTE_SCHEMA, **_snapshot(body)}


def recompute_judgments(
    episodes: Iterable[Episode],
    new_judge_fn: Callable[[Episode], Judgment],
    old_judgments: Iterable[Judgment],
    *,
    cache: VerdictCache | None = None,
    judge_digest: str | None = None,
) -> RecomputeResult:
    """Re-score stored episodes with a new judge. No agent is run.

    Each new verdict is compared with every old judgment of that episode. Pass
    both cache and judge_digest to skip episodes this judge has already scored.
    An exception from the judge is reported in errors and never as a verdict.
    """
    if cache is not None and judge_digest is None:
        raise ValueError("A cache lookup needs the new judge's judge_digest")
    old_by_episode: dict[str, list[Judgment]] = {}
    for old in old_judgments:
        old_by_episode.setdefault(old.episode_digest, []).append(old)

    judgments: list[Judgment] = []
    changed: list[dict[str, Any]] = []
    score_changed: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    not_judged_before: list[str] = []
    challenges: list[Challenge] = []
    unchanged = calls = hits = 0

    unique = {episode.episode_digest: episode for episode in episodes}
    for digest, episode in unique.items():
        new = None
        if cache is not None and judge_digest is not None:
            new = cache.get(episode, judge_digest)
        if new is not None:
            hits += 1
        else:
            calls += 1
            try:
                # A judge may modify what it is given. Give it a copy.
                new = new_judge_fn(replace(episode))
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                errors.append({"episode_digest": digest, "error": error})
                continue
            if not isinstance(new, Judgment):
                raise TypeError("new_judge_fn must return a Judgment")
            if new.episode_digest != digest:
                raise ProtocolError("The new judge returned another episode's digest")
            judge_digest = judge_digest or new.judge_digest
            if new.judge_digest != judge_digest:
                raise ProtocolError("The new judge's judge_digest is not the expected")
            if cache is not None:
                cache.put(episode, new)
        judgments.append(new)

        if digest not in old_by_episode:
            not_judged_before.append(digest)
        for old in old_by_episode.get(digest, []):
            row = {
                "episode_digest": digest,
                "old_judge_digest": old.judge_digest,
                "new_judge_digest": new.judge_digest,
                "old_verdict": old.verdict,
                "new_verdict": new.verdict,
                "old_score": old.score,
                "new_score": new.score,
            }
            if old.verdict != new.verdict:
                changed.append(row)
                challenges.append(Challenge(old, new))
            elif old.score != new.score:
                score_changed.append(row)
            else:
                unchanged += 1

    return RecomputeResult(
        judgments=judgments,
        changed=changed,
        score_changed=score_changed,
        unchanged=unchanged,
        not_judged_before=not_judged_before,
        missing_episodes=[d for d in old_by_episode if d not in unique],
        errors=errors,
        judge_calls=calls,
        cache_hits=hits,
        challenges=challenges,
    )


# ---------------------------------------------------------------------------
# Transparency log
# ---------------------------------------------------------------------------


def _leaf_hash(judgment: Judgment) -> str:
    # The prefixes stop a tree node from being passed off as a leaf (RFC 6962).
    return hashlib.sha256(b"\0" + canonical_json(judgment.to_dict())).hexdigest()


def _node_hash(left: str, right: str) -> str:
    data = b"\1" + bytes.fromhex(left) + bytes.fromhex(right)
    return hashlib.sha256(data).hexdigest()


def _split(size: int) -> int:
    """The largest power of two below size."""
    return 1 << ((size - 1).bit_length() - 1)


def _merkle_root(leaves: Sequence[str]) -> str:
    if len(leaves) == 1:
        return leaves[0]
    k = _split(len(leaves))
    return _node_hash(_merkle_root(leaves[:k]), _merkle_root(leaves[k:]))


def _audit_path(leaves: Sequence[str], index: int) -> list[str]:
    if len(leaves) == 1:
        return []
    k = _split(len(leaves))
    if index < k:
        return [*_audit_path(leaves[:k], index), _merkle_root(leaves[k:])]
    return [*_audit_path(leaves[k:], index - k), _merkle_root(leaves[:k])]


def _root_from_path(leaf: str, index: int, size: int, path: Sequence[str]) -> str:
    if size == 1:
        if path:
            raise ProtocolError("The inclusion proof is too long")
        return leaf
    if not path:
        raise ProtocolError("The inclusion proof is too short")
    k = _split(size)
    if index < k:
        return _node_hash(_root_from_path(leaf, index, k, path[:-1]), path[-1])
    right = _root_from_path(leaf, index - k, size - k, path[:-1])
    return _node_hash(path[-1], right)


class _Frontier:
    """Merkle root of a growing list, in O(log n) per new leaf."""

    def __init__(self) -> None:
        self._peaks: list[tuple[int, str]] = []

    def add(self, leaf: str) -> str:
        """Add a leaf and return the new root."""
        size = 1
        while self._peaks and self._peaks[-1][0] == size:
            leaf = _node_hash(self._peaks.pop()[1], leaf)
            size *= 2
        self._peaks.append((size, leaf))
        root = self._peaks[-1][1]
        for _, peak in reversed(self._peaks[:-1]):
            root = _node_hash(peak, root)
        return root


_HEAD_FIELDS = {
    "schema_version",
    "tree_size",
    "leaf_hash",
    "previous_head_hash",
    "root_hash",
    "signature",
}


def _check_head(head: Any, log_public_key: str) -> None:
    _check_keys(head, _HEAD_FIELDS, HEAD_SCHEMA)
    if type(head["tree_size"]) is not int or head["tree_size"] < 1:
        raise ProtocolError("tree_size must be a positive integer")
    for name in ("leaf_hash", "previous_head_hash", "root_hash"):
        _check_hex(name, head[name])
    body = {k: v for k, v in head.items() if k != "signature"}
    _check_signature(HEAD_TAG, body, head["signature"], log_public_key)


class TransparencyLog:
    """Append-only log of judgments.

    Each entry holds a judgment and a signed head. The head commits to the
    Merkle root of every judgment so far and to the head before it.

    Readers must get the log's public key from somewhere other than the log. A
    log cut short is still valid by itself, so pass a head you saved earlier
    to verify() to detect removed entries.
    """

    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        self._private_key: Ed25519PrivateKey | None = private_key
        self.public_key_hex = public_key_hex(private_key)
        self._entries: list[tuple[Judgment, dict[str, Any]]] = []
        self._frontier = _Frontier()

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def judgments(self) -> tuple[Judgment, ...]:
        return tuple(judgment for judgment, _ in self._entries)

    @property
    def head(self) -> dict[str, Any] | None:
        """The latest signed head. Save it to check the log later."""
        return dict(self._entries[-1][1]) if self._entries else None

    def append(self, judgment: Judgment) -> dict[str, Any]:
        """Add a judgment and return the new signed head."""
        if self._private_key is None:
            raise ProtocolError("This log was loaded without its private key")
        if judgment.signature is not None:
            judgment.check_signature()
        judgment = Judgment.from_dict(judgment.to_dict())
        leaf = _leaf_hash(judgment)
        body = {
            "schema_version": HEAD_SCHEMA,
            "tree_size": len(self) + 1,
            "leaf_hash": leaf,
            "previous_head_hash": content_digest(self.head) if self.head else GENESIS,
            "root_hash": self._frontier.add(leaf),
        }
        signature = self._private_key.sign(HEAD_TAG + canonical_json(body)).hex()
        self._entries.append((judgment, {**body, "signature": signature}))
        return dict(self._entries[-1][1])

    def verify(
        self,
        log_public_key: str | None = None,
        *,
        earlier_head: Mapping[str, Any] | None = None,
    ) -> None:
        """Recheck every entry. Raise ProtocolError on the first problem.

        With earlier_head, also check that nothing up to it was changed or
        removed.
        """
        key = log_public_key or self.public_key_hex
        previous, frontier = GENESIS, _Frontier()
        for size, (judgment, head) in enumerate(self._entries, 1):
            _check_head(head, key)
            if judgment.signature is not None:
                judgment.check_signature()
            leaf = _leaf_hash(judgment)
            if (
                head["tree_size"] != size
                or head["leaf_hash"] != leaf
                or head["previous_head_hash"] != previous
                or head["root_hash"] != frontier.add(leaf)
            ):
                raise ProtocolError(f"Log entry {size} does not match its head")
            previous = content_digest(head)
        if earlier_head is not None:
            _check_head(earlier_head, key)
            size = earlier_head["tree_size"]
            if size > len(self) or self._entries[size - 1][1] != earlier_head:
                raise ProtocolError("The log does not extend the earlier head")

    def prove_inclusion(self, index: int) -> dict[str, Any]:
        """Prove that entry index (from 0) is in the log at its current size."""
        if type(index) is not int or not 0 <= index < len(self):
            raise ProtocolError("No such log entry")
        leaves = [head["leaf_hash"] for _, head in self._entries]
        return {
            "schema_version": PROOF_SCHEMA,
            "leaf_index": index,
            "audit_path": _audit_path(leaves, index),
            "head": self.head,
        }

    def dumps(self) -> bytes:
        """One canonical JSON line per entry."""
        return b"".join(
            canonical_json({"head": head, "judgment": judgment.to_dict()}) + b"\n"
            for judgment, head in self._entries
        )

    @classmethod
    def loads(
        cls,
        data: bytes,
        log_public_key: str,
        *,
        private_key: Ed25519PrivateKey | None = None,
        earlier_head: Mapping[str, Any] | None = None,
    ) -> TransparencyLog:
        """Load and verify a log. Any changed byte raises ProtocolError.

        The private key is needed only to append.
        """
        _check_hex("log_public_key", log_public_key)
        if private_key is not None and public_key_hex(private_key) != log_public_key:
            raise ProtocolError("The private key does not match the log's public key")
        log = cls.__new__(cls)
        log._private_key = private_key
        log.public_key_hex = log_public_key
        log._entries = []
        log._frontier = _Frontier()
        *lines, rest = data.split(b"\n")
        if rest:
            raise ProtocolError("The log must end with a newline")
        for line in lines:
            try:
                entry = json.loads(line.decode("utf-8"))
            except (ValueError, RecursionError) as exc:
                raise ProtocolError("A log line is not valid JSON") from exc
            if not isinstance(entry, dict) or set(entry) != {"head", "judgment"}:
                raise ProtocolError("A log entry needs a head and a judgment")
            judgment = Judgment.from_dict(entry["judgment"])
            log._entries.append((judgment, entry["head"]))
            log._frontier.add(_leaf_hash(judgment))
        log.verify(earlier_head=earlier_head)
        # Rejects respellings that parse to the same data, such as "\u0061".
        if log.dumps() != data:
            raise ProtocolError("The log is not in canonical form")
        return log


def verify_inclusion(judgment: Judgment, proof: Any, log_public_key: str) -> None:
    """Check a judgment against a proof, without the rest of the log.

    Raise ProtocolError if it was not in the log that log_public_key signed.
    """
    keys = {"schema_version", "leaf_index", "audit_path", "head"}
    _check_keys(proof, keys, PROOF_SCHEMA)
    head, index, path = proof["head"], proof["leaf_index"], proof["audit_path"]
    _check_head(head, log_public_key)
    if type(index) is not int or not 0 <= index < head["tree_size"]:
        raise ProtocolError("leaf_index is outside the log")
    if not isinstance(path, list):
        raise ProtocolError("audit_path must be a list")
    for node in path:
        _check_hex("audit_path", node)
    root = _root_from_path(_leaf_hash(judgment), index, head["tree_size"], path)
    if root != head["root_hash"]:
        raise ProtocolError("The judgment is not in this log")
