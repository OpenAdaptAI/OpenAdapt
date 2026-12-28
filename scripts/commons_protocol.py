"""Commons protocol: Episode, Judgment and Challenge records, and a judgment log.

An Episode is what an agent did. A Judgment is one judge's verdict on it. A
Challenge holds the Judgments of one Episode once any two of them disagree. Each
record has a SHA-256 digest of its canonical JSON, so a changed record gets a
new digest.

VerdictCache and recompute_judgments re-score stored episodes with a new judge
without running an agent. TransparencyLog is an append-only, signed Merkle log
of Judgments. SQLiteTransparencyLog is the same log in a file, for logs that do
not fit in memory. See commons/PROTOCOL_1000X.md for the guarantees and limits.

Uses the standard library and `cryptography` only.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

EPISODE_SCHEMA = "commons.episode/1.0"
JUDGMENT_SCHEMA = "commons.judgment/1.0"
CHALLENGE_SCHEMA = "commons.challenge/1.1"
HEAD_SCHEMA = "commons.log_head/1.0"
PROOF_SCHEMA = "commons.inclusion_proof/1.0"
RECOMPUTE_SCHEMA = "commons.recompute/1.0"

JUDGE_KINDS = ("code", "vlm", "human")
VERDICTS = ("right", "wrong", "cant_tell")
# The words the Second Opinion page uses for the same three verdicts.
WEB_VERDICTS = {"valid": "right", "false_pass": "wrong", "cant_tell": "cant_tell"}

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

    Every field is JSON data. Put a small file in as text or base64. For a
    large one, put in its SHA-256 and store the file under that name. A path
    without a SHA-256 does not cover the contents. trajectory is a list of step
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

    @classmethod
    def from_web_export(cls, row: Any) -> Judgment:
        """Load one row of the Second Opinion page's JSONL export.

        The verdict is worked out again from q1 and q2. A row that states a
        different one is refused, and so is a row without an episode_digest or
        a judge_digest, because neither can be guessed. Fields that a Judgment
        does not have, such as case_id and trust_tier, are kept in evidence.
        """
        if not isinstance(row, dict):
            raise ProtocolError("A web export row must be a JSON object")
        needed = ("case_id", "q1", "q2", "episode_digest", "judge_digest")
        for name in (*needed, "timestamp_utc"):
            if not row.get(name):
                raise ProtocolError(f"The web export row has no {name}")
        for name in ("schema", "schema_version"):
            if row.get(name, JUDGMENT_SCHEMA) != JUDGMENT_SCHEMA:
                raise ProtocolError(f"Expected {name} {JUDGMENT_SCHEMA}")
        if row.get("signature") is not None:
            raise ProtocolError("A signature on a web export row cannot be kept")

        answers = (row["q1"], row["q2"])
        if any(answer not in ("yes", "no", "cant_tell") for answer in answers):
            raise ProtocolError("q1 and q2 must be yes, no or cant_tell")
        if "no" in answers:
            verdict = "wrong"
        else:
            verdict = "right" if answers == ("yes", "yes") else "cant_tell"
        for name in ("derived_verdict", "verdict"):
            stated = row.get(name)
            if stated is not None and verdict not in (
                stated,
                WEB_VERDICTS.get(stated) if isinstance(stated, str) else None,
            ):
                raise ProtocolError(f"{name} does not follow from q1 and q2")

        # The page writes milliseconds. A Judgment's time has whole seconds.
        # Evidence keeps the original.
        time = row["timestamp_utc"]
        if not isinstance(time, str):
            raise ProtocolError("timestamp_utc must be text")
        whole = re.sub(r"\.\d+Z\Z", "Z", time)
        own = {f.name for f in fields(cls)} | {"schema", "schema_version"}
        evidence = {k: v for k, v in row.items() if k not in own}
        evidence["source"] = "second_opinion_web"
        if whole != time:
            evidence["web_timestamp_utc"] = time
        if row.get("evidence") is not None:
            evidence["web_evidence"] = row["evidence"]
        return cls(
            episode_digest=row["episode_digest"],
            judge_digest=row["judge_digest"],
            judge_kind=row.get("judge_kind") or "human",
            verdict=verdict,
            score=row.get("score"),
            evidence=evidence,
            uncertainty=row.get("uncertainty"),
            timestamp_utc=whole,
        )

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


@dataclass(eq=False)
class Challenge:
    """Every judgment of one disputed episode, and the one that settled it.

    There is one challenge per episode, however many judges vote. The order of
    the votes does not change its digest. An open challenge grows through add().
    """

    judgments: list[Judgment]
    resolution: Judgment | None = None

    def __post_init__(self) -> None:
        unique = {j.judgment_digest: j for j in self.judgments}
        self.judgments = list(unique.values())
        self._digests = set(unique)
        if len({j.episode_digest for j in self.judgments}) > 1:
            raise ProtocolError("The judgments are about different episodes")
        if len({j.verdict for j in self.judgments}) < 2:
            raise ProtocolError("The judgments agree")
        if self.resolution is None:
            return
        if self.resolution.episode_digest != self.episode_digest:
            raise ProtocolError("The resolution is about a different episode")
        if self.resolution.verdict == "cant_tell":
            raise ProtocolError("cant_tell does not resolve a challenge")
        if any(j.judge_digest == self.resolution.judge_digest for j in self.judgments):
            raise ProtocolError("A judge cannot resolve its own challenge")

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Challenge):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    __hash__ = None  # type: ignore[assignment]

    @property
    def episode_digest(self) -> str:
        return self.judgments[0].episode_digest

    @property
    def disagreement_kind(self) -> str:
        """The strongest disagreement between any two of the judgments."""
        judges: dict[str, set[str]] = {verdict: set() for verdict in VERDICTS}
        for judgment in self.judgments:
            judges[judgment.verdict].add(judgment.judge_digest)

        def two_judges(a: str, b: str) -> bool:
            return bool(judges[a] and judges[b]) and len(judges[a] | judges[b]) > 1

        if two_judges("right", "wrong"):
            return "right_vs_wrong"
        if two_judges("right", "cant_tell") or two_judges("wrong", "cant_tell"):
            return "one_cant_tell"
        return "same_judge_changed_verdict"

    @property
    def status(self) -> str:
        return "open" if self.resolution is None else "resolved"

    @property
    def challenge_id(self) -> str:
        """Depends on the episode only, so votes and rulings do not change it."""
        return _challenge_id(self.episode_digest)

    def _content(self) -> dict[str, Any]:
        ordered = sorted(self.judgments, key=lambda j: j.judgment_digest)
        return {
            "schema_version": CHALLENGE_SCHEMA,
            "challenge_id": self.challenge_id,
            "episode_digest": self.episode_digest,
            "judgments": [j.to_dict() for j in ordered],
            "disagreement_kind": self.disagreement_kind,
            "status": self.status,
            "resolution": self.resolution.to_dict() if self.resolution else None,
        }

    @property
    def challenge_digest(self) -> str:
        """Digest of the whole record, including its status and resolution."""
        return content_digest(self._content())

    def add(self, judgment: Judgment) -> None:
        """Append one vote. The cost does not depend on how many there are."""
        if self.resolution is not None:
            raise ProtocolError("The challenge is already resolved")
        if judgment.episode_digest != self.episode_digest:
            raise ProtocolError("The judgment is about a different episode")
        digest = judgment.judgment_digest
        if digest not in self._digests:
            self._digests.add(digest)
            self.judgments.append(judgment)

    def resolve(self, judgment: Judgment) -> Challenge:
        """Return a resolved copy. A different judge must decide right or wrong."""
        if self.resolution is not None:
            raise ProtocolError("The challenge is already resolved")
        return replace(self, resolution=judgment)

    def to_dict(self) -> dict[str, Any]:
        return {**self._content(), "challenge_digest": self.challenge_digest}

    @classmethod
    def from_dict(cls, data: Any) -> Challenge:
        if not isinstance(data, dict) or not isinstance(data.get("judgments"), list):
            raise ProtocolError(f"Expected exactly the fields of {CHALLENGE_SCHEMA}")
        settled = data.get("resolution")
        challenge = cls(
            [Judgment.from_dict(j) for j in data["judgments"]],
            None if settled is None else Judgment.from_dict(settled),
        )
        if canonical_json(challenge.to_dict()) != canonical_json(data):
            raise ProtocolError("The challenge does not match its own judgments")
        return challenge


def _challenge_id(episode_digest: str) -> str:
    return content_digest(
        {"schema_version": CHALLENGE_SCHEMA, "episode_digest": episode_digest}
    )


class JudgmentBook:
    """Collects judgments and keeps one Challenge per disputed episode."""

    def __init__(self, judgments: Iterable[Judgment] = ()) -> None:
        self._by_episode: dict[str, dict[str, Judgment]] = {}
        self.challenges: dict[str, Challenge] = {}
        for judgment in judgments:
            self.add(judgment)

    def add(self, judgment: Judgment) -> list[Challenge]:
        """Store a judgment. Return the challenge if this one opened it.

        A later vote joins the open challenge at a fixed cost. Once a challenge
        is settled, votes that agree with the ruling are only stored. A vote
        that disagrees with the ruling opens the challenge again, and the old
        ruling becomes one of its judgments.
        """
        episode = judgment.episode_digest
        known = self._by_episode.setdefault(episode, {})
        digest = judgment.judgment_digest
        if digest in known:
            return []
        # Until a challenge opens, every known verdict is the same, so one
        # comparison is enough.
        first = next(iter(known.values()), judgment)
        known[digest] = judgment
        challenge_id = _challenge_id(episode)
        challenge = self.challenges.get(challenge_id)
        if challenge is None:
            if first.verdict == judgment.verdict:
                return []
        elif challenge.resolution is None:
            challenge.add(judgment)
            return []
        elif challenge.resolution.verdict == judgment.verdict:
            return []
        self.challenges[challenge_id] = Challenge(list(known.values()))
        return [self.challenges[challenge_id]]

    def judgments(self, episode_digest: str) -> list[Judgment]:
        return list(self._by_episode.get(episode_digest, {}).values())

    def resolve(self, challenge_id: str, judgment: Judgment) -> Challenge:
        """Settle one challenge. The deciding judgment is stored as well."""
        if challenge_id not in self.challenges:
            raise ProtocolError("Unknown challenge")
        resolved = self.challenges[challenge_id].resolve(judgment)
        known = self._by_episode[judgment.episode_digest]
        known[judgment.judgment_digest] = judgment
        self.challenges[challenge_id] = resolved
        return resolved


# ---------------------------------------------------------------------------
# Verdict cache and re-scoring
# ---------------------------------------------------------------------------


def _has_content(value: Any) -> bool:
    """False for None, blank text, and containers with nothing else in them."""
    if isinstance(value, dict):
        return any(map(_has_content, value.values()))
    if isinstance(value, list):
        return any(map(_has_content, value))
    return bool(value.strip()) if isinstance(value, str) else value is not None


class VerdictCache:
    """Verdicts keyed by (end_state_digest, judge_digest, image_digest).

    An episode with no recorded end state, such as {"screenshot": None}, is
    never cached. All such episodes share one digest but not one result.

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
        if not _has_content(episode.end_state):
            return None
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
        if not _has_content(episode.end_state):
            return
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
            elif old.score != new.score:
                score_changed.append(row)
            else:
                unchanged += 1
        old_verdicts = {old.verdict for old in old_by_episode.get(digest, [])}
        if old_verdicts - {new.verdict}:
            challenges.append(Challenge([*old_by_episode[digest], new]))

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


def _audit_path(
    root: Callable[[int, int], str], start: int, size: int, index: int
) -> list[str]:
    """root(start, size) gives the Merkle root of that range of leaves."""
    if size == 1:
        return []
    k = _split(size)
    if index < k:
        return [*_audit_path(root, start, k, index), root(start + k, size - k)]
    return [*_audit_path(root, start + k, size - k, index - k), root(start, k)]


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

    def __init__(self, peaks: Iterable[tuple[int, str]] = ()) -> None:
        # The complete subtrees, largest first, as (number of leaves, root).
        self._peaks = list(peaks)
        # The subtrees that the last leaf completed. Item n has 2**n leaves.
        self.completed: list[str] = []

    def add(self, leaf: str) -> str:
        """Add a leaf and return the new root."""
        size = 1
        self.completed = [leaf]
        while self._peaks and self._peaks[-1][0] == size:
            leaf = _node_hash(self._peaks.pop()[1], leaf)
            size *= 2
            self.completed.append(leaf)
        self._peaks.append((size, leaf))
        return self.root

    @property
    def root(self) -> str:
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


def _sign_head(
    private_key: Ed25519PrivateKey,
    size: int,
    leaf: str,
    previous: Mapping[str, Any] | None,
    root: str,
) -> dict[str, Any]:
    body = {
        "schema_version": HEAD_SCHEMA,
        "tree_size": size,
        "leaf_hash": leaf,
        "previous_head_hash": content_digest(previous) if previous else GENESIS,
        "root_hash": root,
    }
    signature = private_key.sign(HEAD_TAG + canonical_json(body)).hex()
    return {**body, "signature": signature}


def _check_entry(
    judgment: Judgment,
    head: Any,
    log_public_key: str,
    size: int,
    previous_head_hash: str,
    frontier: _Frontier,
) -> None:
    """Check entry number size and add its leaf to frontier."""
    _check_head(head, log_public_key)
    if judgment.signature is not None:
        judgment.check_signature()
    leaf = _leaf_hash(judgment)
    if (
        head["tree_size"] != size
        or head["leaf_hash"] != leaf
        or head["previous_head_hash"] != previous_head_hash
        or head["root_hash"] != frontier.add(leaf)
    ):
        raise ProtocolError(f"Log entry {size} does not match its head")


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
        root = self._frontier.add(leaf)
        head = _sign_head(self._private_key, len(self) + 1, leaf, self.head, root)
        self._entries.append((judgment, head))
        return dict(head)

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
            _check_entry(judgment, head, key, size, previous, frontier)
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

        def root(start: int, size: int) -> str:
            return _merkle_root(leaves[start : start + size])

        return {
            "schema_version": PROOF_SCHEMA,
            "leaf_index": index,
            "audit_path": _audit_path(root, 0, len(self), index),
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


_SQLITE_VERSION = 1
_SQLITE_SCHEMA = """
CREATE TABLE entries (
    seq INTEGER PRIMARY KEY,
    episode_digest TEXT NOT NULL,
    judge_digest TEXT NOT NULL,
    judgment BLOB NOT NULL,
    head BLOB NOT NULL
);
CREATE INDEX entries_by_episode ON entries (episode_digest);
CREATE INDEX entries_by_judge ON entries (judge_digest);
CREATE TABLE nodes (
    level INTEGER NOT NULL,
    idx INTEGER NOT NULL,
    hash TEXT NOT NULL,
    PRIMARY KEY (level, idx)
) WITHOUT ROWID;
"""


class SQLiteTransparencyLog:
    """The same log as TransparencyLog, kept in a SQLite file.

    Heads and proofs are identical to those of TransparencyLog. Entries are
    numbered from 1 by seq, which is also the tree size of that entry's head.
    The nodes table holds the root of every complete Merkle subtree, so an
    append or a proof reads O(log n) rows. No method loads the whole log.

    Without a private key the file is opened read-only, and log_public_key is
    required. As with TransparencyLog, only a head you saved earlier can show
    that recent entries were removed.
    """

    def __init__(
        self,
        path: str | Path,
        private_key: Ed25519PrivateKey | None = None,
        *,
        log_public_key: str | None = None,
    ) -> None:
        own_key = public_key_hex(private_key) if private_key else None
        key = log_public_key or own_key
        if key is None:
            raise ProtocolError("Pass the private key or the log's public key")
        _check_hex("log_public_key", key)
        if own_key not in (None, key):
            raise ProtocolError("The private key does not match the log's public key")
        self._private_key = private_key
        self.public_key_hex = key
        target = str(path)
        if private_key is None:
            target = Path(path).resolve().as_uri() + "?mode=ro"
        try:
            self._db = sqlite3.connect(
                target, uri=private_key is None, isolation_level=None
            )
        except sqlite3.Error as exc:
            raise ProtocolError(f"Cannot open the log: {exc}") from exc
        try:
            if private_key is not None:
                with self._transaction():
                    if self._version() == 0:
                        for statement in _SQLITE_SCHEMA.split(";"):
                            self._db.execute(statement)
                        self._db.execute(f"PRAGMA user_version = {_SQLITE_VERSION}")
            if self._version() != _SQLITE_VERSION:
                raise ProtocolError("This is not a commons judgment log")
            if head := self.head:
                _check_head(head, key)
        except sqlite3.DatabaseError as exc:
            self.close()
            raise ProtocolError(f"Cannot open the log: {exc}") from exc
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> SQLiteTransparencyLog:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _version(self) -> int:
        return self._db.execute("PRAGMA user_version").fetchone()[0]

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        # IMMEDIATE takes the write lock first, so two writers cannot both
        # extend the same head.
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def __len__(self) -> int:
        return self._db.execute("SELECT max(seq) FROM entries").fetchone()[0] or 0

    def _head_at(self, seq: int) -> dict[str, Any]:
        row = self._db.execute(
            "SELECT head FROM entries WHERE seq = ?", (seq,)
        ).fetchone()
        if row is None:
            raise ProtocolError(f"Log entry {seq} is missing")
        return _parse_blob(row[0])

    @property
    def head(self) -> dict[str, Any] | None:
        """The latest signed head. Save it to check the log later."""
        size = len(self)
        return self._head_at(size) if size else None

    def _range_root(self, start: int, size: int) -> str:
        """Merkle root of a range of leaves, from the stored subtrees."""
        k = _split(size) if size > 1 else 0
        if size == 2 * k or size == 1:
            level = size.bit_length() - 1
            row = self._db.execute(
                "SELECT hash FROM nodes WHERE level = ? AND idx = ?",
                (level, start >> level),
            ).fetchone()
            if row is None:
                raise ProtocolError("A Merkle node is missing from the log")
            _check_hex("node hash", row[0])
            return row[0]
        return _node_hash(
            self._range_root(start, k), self._range_root(start + k, size - k)
        )

    def _frontier_at(self, size: int, head: Mapping[str, Any] | None) -> _Frontier:
        """Load the subtrees that cover the first size leaves. Check them."""
        peaks, start = [], 0
        for level in reversed(range(size.bit_length())):
            if size >> level & 1:
                peaks.append((1 << level, self._range_root(start, 1 << level)))
                start += 1 << level
        frontier = _Frontier(peaks)
        if head is not None and frontier.root != head["root_hash"]:
            raise ProtocolError("The stored Merkle nodes do not match the signed head")
        return frontier

    def append(self, judgment: Judgment) -> dict[str, Any]:
        """Add a judgment and return the new signed head."""
        head = self.extend([judgment])
        assert head is not None
        return head

    def extend(self, judgments: Iterable[Judgment]) -> dict[str, Any] | None:
        """Add judgments in one transaction, all or none. Return the last head.

        This is much faster than append() in a loop, which syncs the disk each
        time.
        """
        if self._private_key is None:
            raise ProtocolError("This log was opened without its private key")
        try:
            with self._transaction():
                size, head = len(self), self.head
                if head is not None:
                    # Never sign on top of a head that someone else wrote.
                    _check_head(head, self.public_key_hex)
                    if head["tree_size"] != size:
                        raise ProtocolError("The latest head has the wrong tree_size")
                frontier = self._frontier_at(size, head)
                for judgment in judgments:
                    if judgment.signature is not None:
                        judgment.check_signature()
                    leaf = _leaf_hash(judgment)
                    root = frontier.add(leaf)
                    size += 1
                    head = _sign_head(self._private_key, size, leaf, head, root)
                    self._db.execute(
                        "INSERT INTO entries VALUES (?, ?, ?, ?, ?)",
                        (
                            size,
                            judgment.episode_digest,
                            judgment.judge_digest,
                            canonical_json(judgment.to_dict()),
                            canonical_json(head),
                        ),
                    )
                    self._db.executemany(
                        "INSERT INTO nodes VALUES (?, ?, ?)",
                        [
                            (level, (size - 1) >> level, node)
                            for level, node in enumerate(frontier.completed)
                        ],
                    )
        except sqlite3.IntegrityError as exc:
            raise ProtocolError(f"The log file is damaged: {exc}") from exc
        return head

    def _rows(
        self, where: str = "", values: tuple = (), after: int = 0
    ) -> Iterator[tuple]:
        """Yield (seq, episode_digest, judge_digest, judgment, head) in order.

        Rows come in pages, so an open iterator does not block a writer.
        """
        while page := self._db.execute(
            f"SELECT * FROM entries WHERE {where} seq > ? ORDER BY seq LIMIT 500",
            (*values, after),
        ).fetchall():
            yield from page
            after = page[-1][0]

    def get(self, seq: int) -> Judgment:
        """The judgment with this number, from 1. One indexed read."""
        row = self._db.execute("SELECT * FROM entries WHERE seq = ?", (seq,)).fetchone()
        if row is None:
            raise ProtocolError("No such log entry")
        return _load_row(row)[0]

    def for_episode(self, episode_digest: str) -> Iterator[Judgment]:
        """Judgments of one episode, oldest first, found by index."""
        for row in self._rows("episode_digest = ? AND", (episode_digest,)):
            yield _load_row(row)[0]

    def for_judge(self, judge_digest: str) -> Iterator[Judgment]:
        """Judgments by one judge, oldest first, found by index."""
        for row in self._rows("judge_digest = ? AND", (judge_digest,)):
            yield _load_row(row)[0]

    def verify(
        self,
        log_public_key: str | None = None,
        *,
        earlier_head: Mapping[str, Any] | None = None,
    ) -> None:
        """Recheck every entry, one at a time. Raise on the first problem."""
        if earlier_head is not None:
            self._check_extends(earlier_head, log_public_key or self.public_key_hex)
        self._verify_after(0, log_public_key or self.public_key_hex)

    def verify_tail(
        self,
        earlier_head: Mapping[str, Any],
        log_public_key: str | None = None,
    ) -> int:
        """Check only what was added after a head you saved and trust.

        First check that the log still holds that head and that its stored
        Merkle nodes give that head's root. Then recheck each later entry.
        Return how many there were. Entries before the head are not read again,
        so run verify() to find damage there.
        """
        key = log_public_key or self.public_key_hex
        self._check_extends(earlier_head, key)
        return self._verify_after(earlier_head["tree_size"], key)

    def _check_extends(self, earlier_head: Mapping[str, Any], key: str) -> None:
        _check_head(earlier_head, key)
        size = earlier_head["tree_size"]
        if size > len(self) or self._head_at(size) != earlier_head:
            raise ProtocolError("The log does not extend the earlier head")

    def _verify_after(self, size: int, key: str) -> int:
        start, last = size, len(self)
        head = self._head_at(size) if size else None
        frontier = self._frontier_at(size, head)
        previous = content_digest(head) if head else GENESIS
        for row in self._rows(after=size):
            size += 1
            if row[0] != size:
                raise ProtocolError(f"Log entry {size} is missing")
            judgment, head = _load_row(row)
            _check_entry(judgment, head, key, size, previous, frontier)
            for level, node in enumerate(frontier.completed):
                if self._range_root((size - 1) >> level << level, 1 << level) != node:
                    raise ProtocolError(f"A Merkle node of entry {size} is wrong")
            previous = content_digest(head)
        if size < last:
            raise ProtocolError(f"Log entry {size + 1} is missing")
        return size - start

    def prove_inclusion(self, index: int) -> dict[str, Any]:
        """Prove that entry index (from 0, so seq - 1) is in the log."""
        size = len(self)
        if type(index) is not int or not 0 <= index < size:
            raise ProtocolError("No such log entry")
        return {
            "schema_version": PROOF_SCHEMA,
            "leaf_index": index,
            "audit_path": _audit_path(self._range_root, 0, size, index),
            "head": self._head_at(size),
        }

    def lines(self) -> Iterator[bytes]:
        """The log as TransparencyLog.dumps() writes it, one line at a time."""
        for row in self._rows():
            judgment, head = _load_row(row)
            entry = {"head": head, "judgment": judgment.to_dict()}
            yield canonical_json(entry) + b"\n"


def _parse_blob(data: Any) -> dict[str, Any]:
    try:
        value = json.loads(data)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ProtocolError("A log entry is not valid JSON") from exc
    if not isinstance(value, dict) or canonical_json(value) != data:
        raise ProtocolError("A log entry is not in canonical form")
    return value


def _load_row(row: tuple) -> tuple[Judgment, dict[str, Any]]:
    """Parse one row. Check that its columns and its head match the judgment."""
    seq, episode_digest, judge_digest, body, head_data = row
    judgment = Judgment.from_dict(_parse_blob(body))
    head = _parse_blob(head_data)
    if (
        judgment.episode_digest != episode_digest
        or judgment.judge_digest != judge_digest
        or head.get("leaf_hash") != _leaf_hash(judgment)
    ):
        raise ProtocolError(f"Log entry {seq} does not match its judgment")
    return judgment, head
