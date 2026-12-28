#!/usr/bin/env python3
"""Galactic-scale verification primitives for OpenAdapt Commons.

Provides five hardened production building blocks with zero required third-party
dependencies beyond Python stdlib (and optional Ed25519 via cryptography):

1. TiledMerkleLog: immutable static-tile transparency log (tile height 8 / 256
   leaves per full tile, partial tiles suffixed .p/{width}.bin), RFC 6962-style
   inclusion and consistency proofs, strict checkpoint verification (no default
   secret, no algorithm downgrade), and sharded benchmark super-roots.
2. CalibratedBayesAdjudicator (alias DawidSkeneAdjudicator): control-calibrated
   log-odds adjudicator with per-episode judge deduplication, strict trust_tier
   allowlist, canonical verdict normalization, and non-punitive abstention.
3. ActiveTestingEstimator: self-normalized Hajek estimator with linearization
   variance and 95% CIs requiring observations in both PASS and FAIL strata
   before emitting a net verified score.
4. EvidenceStore: zero-copy reference manifests, default-restricted licenses,
   strict regex-validated R2/S3 CAS keys, and Model C tenant isolation (never
   deduplicating blobs across tenants).
5. AdapterRegistry: canonical commons.episode/1.0 normalizer for 9+ benchmarks
   and Harbor/ATIF v1 & v2 JSONL with strict score/boolean/license parsing.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
from pathlib import Path
import re
from typing import Any


LEAF_PREFIX = b"\x00"
NODE_PREFIX = b"\x01"
DEFAULT_TILE_HEIGHT = 8  # 256 leaves per static CDN tile

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
TENANT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
EXT_RE = re.compile(r"^[a-z0-9]{1,10}$")

TRUSTED_TIERS = frozenset({"verified_account", "expert_auditor", "maintainer"})
VERDICT_MAP = {
    "valid": "valid",
    "right": "valid",
    "false_pass": "false_pass",
    "wrong": "false_pass",
    "cant_tell": "cant_tell",
}


def canonical_json_bytes(obj: Any) -> bytes:
    """Deterministic UTF-8 JSON bytes matching commons_protocol.py."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _leaf_hash(payload: bytes) -> bytes:
    return hashlib.sha256(LEAF_PREFIX + payload).digest()


def _node_hash(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(NODE_PREFIX + left + right).digest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mth(leaves: list[bytes]) -> bytes:
    """RFC 6962 Merkle Tree Hash over a non-empty slice of leaf hashes."""
    n = len(leaves)
    if n == 0:
        return hashlib.sha256(b"").digest()
    if n == 1:
        return leaves[0]
    k = 1 << ((n - 1).bit_length() - 1)
    return _node_hash(_mth(leaves[:k]), _mth(leaves[k:]))


# ---------------------------------------------------------------------------
# 1. Tiled Static Merkle Transparency Log (RFC 6962 / C2SP tlog-tiles)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SignedCheckpoint:
    origin: str
    tree_size: int
    root_hash: str
    timestamp_utc: str
    key_id: str
    signature_hex: str
    algorithm: str

    def body_bytes(self) -> bytes:
        return (
            f"{self.origin}\n{self.tree_size}\n{self.root_hash}\n"
            f"{self.timestamp_utc}\n{self.algorithm}\n{self.key_id}\n"
        ).encode("utf-8")


@dataclass(frozen=True)
class InclusionProof:
    leaf_index: int
    tree_size: int
    leaf_hash: str
    audit_path: tuple[str, ...]
    root_hash: str


@dataclass(frozen=True)
class ConsistencyProof:
    old_size: int
    new_size: int
    old_root: str
    new_root: str
    path: tuple[str, ...]


class TiledMerkleLog:
    """Append-only Merkle log publishing immutable static tiles for CDN serving."""

    def __init__(
        self,
        origin: str = "openadapt.ai/commons/log/v1",
        tile_height: int = DEFAULT_TILE_HEIGHT,
        hmac_secret: bytes | None = None,
        ed25519_private_key: Any | None = None,
    ) -> None:
        if tile_height < 1 or tile_height > 16:
            raise ValueError("tile_height must be between 1 and 16")
        if hmac_secret is not None and len(hmac_secret) < 16:
            raise ValueError("hmac_secret must be at least 16 bytes")
        self.origin = origin
        self.tile_height = tile_height
        self.tile_width = 1 << tile_height
        self._leaves: list[bytes] = []
        self._levels: list[list[bytes]] = []
        self._dirty = True
        self._hmac_secret = hmac_secret
        self._ed25519_key = ed25519_private_key

    @property
    def size(self) -> int:
        return len(self._leaves)

    def append(self, entry: Any) -> int:
        raw = entry if isinstance(entry, bytes) else canonical_json_bytes(entry)
        self._leaves.append(_leaf_hash(raw))
        self._dirty = True
        return len(self._leaves) - 1

    def extend(self, entries: list[Any]) -> int:
        for entry in entries:
            raw = entry if isinstance(entry, bytes) else canonical_json_bytes(entry)
            self._leaves.append(_leaf_hash(raw))
        self._dirty = True
        return len(self._leaves)

    def _rebuild(self) -> None:
        if not self._dirty:
            return
        if not self._leaves:
            self._levels = [[hashlib.sha256(b"").digest()]]
            self._dirty = False
            return
        levels: list[list[bytes]] = [list(self._leaves)]
        cur = levels[0]
        while len(cur) > 1:
            nxt: list[bytes] = []
            for i in range(0, len(cur), 2):
                if i + 1 < len(cur):
                    nxt.append(_node_hash(cur[i], cur[i + 1]))
                else:
                    nxt.append(cur[i])
            levels.append(nxt)
            cur = nxt
        self._levels = levels
        self._dirty = False

    def root_hash(self) -> str:
        self._rebuild()
        return self._levels[-1][0].hex()

    def inclusion_proof(self, leaf_index: int) -> InclusionProof:
        self._rebuild()
        n = len(self._leaves)
        if leaf_index < 0 or leaf_index >= n:
            raise IndexError(f"leaf_index {leaf_index} out of range for size {n}")
        path: list[str] = []
        idx = leaf_index
        for level in self._levels[:-1]:
            sibling = idx ^ 1
            if sibling < len(level):
                path.append(level[sibling].hex())
            idx //= 2
        return InclusionProof(
            leaf_index=leaf_index,
            tree_size=n,
            leaf_hash=self._leaves[leaf_index].hex(),
            audit_path=tuple(path),
            root_hash=self._levels[-1][0].hex(),
        )

    @staticmethod
    def verify_inclusion(proof: InclusionProof, trusted_root: str | None = None) -> bool:
        expected_root = trusted_root if trusted_root is not None else proof.root_hash
        if not SHA256_RE.match(expected_root) or not SHA256_RE.match(proof.leaf_hash):
            return False
        if proof.leaf_index < 0 or proof.leaf_index >= proof.tree_size:
            return False
        try:
            cur = bytes.fromhex(proof.leaf_hash)
        except ValueError:
            return False
        if len(cur) != 32:
            return False
        idx = proof.leaf_index
        level_size = proof.tree_size
        path_iter = iter(proof.audit_path)
        while level_size > 1:
            sibling = idx ^ 1
            if sibling < level_size:
                try:
                    sib_hex = next(path_iter)
                except StopIteration:
                    return False
                if not SHA256_RE.match(sib_hex):
                    return False
                sib_bytes = bytes.fromhex(sib_hex)
                cur = _node_hash(cur, sib_bytes) if idx % 2 == 0 else _node_hash(sib_bytes, cur)
            idx //= 2
            level_size = (level_size + 1) // 2
        try:
            next(path_iter)
            return False
        except StopIteration:
            return cur.hex() == expected_root

    def consistency_proof(self, old_size: int) -> ConsistencyProof:
        """RFC 6962 consistency proof showing the current tree extends old_size."""
        n = len(self._leaves)
        if old_size < 0 or old_size > n:
            raise ValueError(f"old_size {old_size} out of range for size {n}")
        old_root = _mth(self._leaves[:old_size]).hex()
        new_root = _mth(self._leaves[:n]).hex()
        if old_size == 0 or old_size == n:
            return ConsistencyProof(old_size, n, old_root, new_root, ())

        def _subproof(m: int, leaves: list[bytes], b: bool) -> list[bytes]:
            size = len(leaves)
            if m == size:
                return [] if b else [_mth(leaves)]
            k = 1 << ((size - 1).bit_length() - 1)
            if m <= k:
                return _subproof(m, leaves[:k], b) + [_mth(leaves[k:])]
            return _subproof(m - k, leaves[k:], False) + [_mth(leaves[:k])]

        nodes = _subproof(old_size, self._leaves[:n], True)
        return ConsistencyProof(
            old_size=old_size,
            new_size=n,
            old_root=old_root,
            new_root=new_root,
            path=tuple(h.hex() for h in nodes),
        )

    @staticmethod
    def verify_consistency(proof: ConsistencyProof) -> bool:
        """Verify an RFC 6962 consistency proof between old_root and new_root."""
        if proof.old_size < 0 or proof.old_size > proof.new_size:
            return False
        if not SHA256_RE.match(proof.old_root) or not SHA256_RE.match(proof.new_root):
            return False
        if proof.old_size == 0:
            return len(proof.path) == 0
        if proof.old_size == proof.new_size:
            return len(proof.path) == 0 and proof.old_root == proof.new_root
        if not proof.path:
            return False
        for h in proof.path:
            if not SHA256_RE.match(h):
                return False

        nodes = [bytes.fromhex(h) for h in proof.path]
        fn = proof.old_size - 1
        sn = proof.new_size - 1
        if (proof.old_size & (proof.old_size - 1)) == 0:
            nodes = [bytes.fromhex(proof.old_root)] + nodes

        while fn & 1:
            fn >>= 1
            sn >>= 1

        fr = nodes[0]
        sr = nodes[0]
        for c in nodes[1:]:
            if sn == 0:
                return False
            if (fn & 1) or fn == sn:
                fr = _node_hash(c, fr)
                sr = _node_hash(c, sr)
                while fn != 0 and (fn & 1) == 0:
                    fn >>= 1
                    sn >>= 1
            else:
                sr = _node_hash(sr, c)
            fn >>= 1
            sn >>= 1

        return sn == 0 and fr.hex() == proof.old_root and sr.hex() == proof.new_root

    def export_static_tiles(self, out_dir: Path) -> dict[str, int]:
        """Write immutable full tiles to tiles/{level}/{index}.bin and partial tiles to .p/{width}.bin."""
        self._rebuild()
        tiles_written = 0
        bytes_written = 0
        for level_idx in range(0, len(self._levels), self.tile_height):
            nodes = self._levels[level_idx]
            tile_level = level_idx // self.tile_height
            level_dir = out_dir / "tiles" / str(tile_level)
            level_dir.mkdir(parents=True, exist_ok=True)
            for start in range(0, len(nodes), self.tile_width):
                tile_idx = start // self.tile_width
                chunk_nodes = nodes[start : start + self.tile_width]
                chunk = b"".join(chunk_nodes)
                if len(chunk_nodes) == self.tile_width:
                    tile_path = level_dir / f"{tile_idx}.bin"
                else:
                    partial_dir = level_dir / f"{tile_idx}.p"
                    partial_dir.mkdir(parents=True, exist_ok=True)
                    tile_path = partial_dir / f"{len(chunk_nodes)}.bin"
                tile_path.write_bytes(chunk)
                tiles_written += 1
                bytes_written += len(chunk)
        return {"tiles_written": tiles_written, "bytes_written": bytes_written}

    def checkpoint(self) -> SignedCheckpoint:
        root = self.root_hash()
        ts = _utc_now_iso()
        if self._ed25519_key is not None:
            pub_raw = self._ed25519_key.public_key().public_bytes_raw()
            key_id = sha256_hex(pub_raw)[:16]
            cp = SignedCheckpoint(self.origin, self.size, root, ts, key_id, "", "ed25519")
            sig = self._ed25519_key.sign(cp.body_bytes()).hex()
            return SignedCheckpoint(self.origin, self.size, root, ts, key_id, sig, "ed25519")
        if self._hmac_secret is not None:
            key_id = sha256_hex(self._hmac_secret)[:16]
            cp = SignedCheckpoint(self.origin, self.size, root, ts, key_id, "", "hmac-sha256")
            sig = hmac.new(self._hmac_secret, cp.body_bytes(), hashlib.sha256).hexdigest()
            return SignedCheckpoint(self.origin, self.size, root, ts, key_id, sig, "hmac-sha256")
        return SignedCheckpoint(self.origin, self.size, root, ts, "unsigned", "", "unsigned")

    def verify_checkpoint(self, cp: SignedCheckpoint) -> bool:
        if cp.origin != self.origin or not SHA256_RE.match(cp.root_hash):
            return False
        body = cp.body_bytes()
        # Pin algorithm strictly: never allow HMAC downgrade when Ed25519 is configured.
        if self._ed25519_key is not None:
            if cp.algorithm != "ed25519":
                return False
            expected_kid = sha256_hex(self._ed25519_key.public_key().public_bytes_raw())[:16]
            if cp.key_id != expected_kid:
                return False
            try:
                self._ed25519_key.public_key().verify(bytes.fromhex(cp.signature_hex), body)
                return True
            except Exception:
                return False
        if self._hmac_secret is not None:
            if cp.algorithm != "hmac-sha256":
                return False
            expected_kid = sha256_hex(self._hmac_secret)[:16]
            if cp.key_id != expected_kid:
                return False
            expected = hmac.new(self._hmac_secret, body, hashlib.sha256).hexdigest()
            return hmac.compare_digest(expected, cp.signature_hex)
        return False


def compute_super_root(shard_roots: dict[str, str]) -> str:
    """Compute a single deterministic global root across benchmark log shards."""
    ordered = sorted(shard_roots.items())
    log = TiledMerkleLog(origin="openadapt.ai/commons/super-root/v1")
    for shard_id, root_hex in ordered:
        log.append({"shard": shard_id, "root_hash": root_hex})
    return log.root_hash()


# ---------------------------------------------------------------------------
# 2. Control-Calibrated Bayesian Adjudicator (Hardened Anti-Gaming)
# ---------------------------------------------------------------------------


@dataclass
class JudgeSkill:
    judge_id: str
    trust_tier: str = "unverified_public"
    tp_false_pass: float = 2.0
    fn_false_pass: float = 1.0
    tn_valid: float = 2.0
    fp_valid: float = 1.0
    cant_tell_count: int = 0
    controls_seen: int = 0
    controls_correct: int = 0
    shadow_weight: float = 1.0

    @property
    def sensitivity(self) -> float:
        return self.tp_false_pass / (self.tp_false_pass + self.fn_false_pass)

    @property
    def specificity(self) -> float:
        return self.tn_valid / (self.tn_valid + self.fp_valid)

    @property
    def effective_weight(self) -> float:
        # Strict allowlist: anything outside TRUSTED_TIERS carries zero weight.
        if self.trust_tier not in TRUSTED_TIERS:
            return 0.0
        return max(0.0, min(1.0, self.shadow_weight))


@dataclass(frozen=True)
class AdjudicationResult:
    episode_id: str
    posterior_false_pass: float
    decision: str
    stopped_early: bool
    weighted_votes: int
    ignored_unverified_votes: int
    duplicate_votes_ignored: int = 0


def normalize_verdict(raw: str) -> str:
    key = str(raw).strip().lower()
    if key not in VERDICT_MAP:
        raise ValueError(f"Unknown verdict label: {raw!r}")
    return VERDICT_MAP[key]


class CalibratedBayesAdjudicator:
    """Control-calibrated log-odds adjudicator with deduplication and allowlist trust."""

    def __init__(
        self,
        prior_false_pass: float = 0.10,
        upper_stop: float = 0.99,
        lower_stop: float = 0.01,
    ) -> None:
        self.prior_false_pass = prior_false_pass
        self.upper_stop = upper_stop
        self.lower_stop = lower_stop
        self.judges: dict[str, JudgeSkill] = {}

    def register_judge(self, judge_id: str, trust_tier: str) -> JudgeSkill:
        """Server-side trust registration (votes cannot self-upgrade trust_tier)."""
        tier = trust_tier if trust_tier in TRUSTED_TIERS else "unverified_public"
        skill = self.judges.get(judge_id)
        if skill is None:
            skill = JudgeSkill(judge_id=judge_id, trust_tier=tier)
            self.judges[judge_id] = skill
        else:
            skill.trust_tier = tier
        return skill

    def record_control_outcome(
        self,
        judge_id: str,
        observed_verdict: str,
        true_verdict: str,
        trust_tier: str = "verified_account",
    ) -> JudgeSkill:
        obs = normalize_verdict(observed_verdict)
        truth = normalize_verdict(true_verdict)
        if truth not in ("valid", "false_pass"):
            raise ValueError("Gold control true_verdict must be 'valid' or 'false_pass'")
        skill = self.register_judge(judge_id, trust_tier=trust_tier)
        skill.controls_seen += 1

        # Honest abstention is tracked separately and never slashed like a wrong answer.
        if obs == "cant_tell":
            skill.cant_tell_count += 1
            return skill

        if obs == truth:
            skill.controls_correct += 1
            skill.shadow_weight = min(1.0, skill.shadow_weight * 1.10 + 0.05)
        else:
            skill.shadow_weight *= 0.35

        if truth == "false_pass":
            if obs == "false_pass":
                skill.tp_false_pass += 1.0
            else:
                skill.fn_false_pass += 1.0
        else:
            if obs == "valid":
                skill.tn_valid += 1.0
            else:
                skill.fp_valid += 1.0
        return skill

    def adjudicate(
        self, episode_id: str, votes: list[dict[str, Any]]
    ) -> AdjudicationResult:
        log_odds = math.log(self.prior_false_pass / (1.0 - self.prior_false_pass))
        weighted_votes = 0
        ignored_unverified = 0
        duplicate_votes = 0
        seen_judges: set[str] = set()

        for vote in votes:
            jid = str(vote["judge_id"])
            if jid in seen_judges:
                duplicate_votes += 1
                continue
            seen_judges.add(jid)

            verdict = normalize_verdict(vote["verdict"])
            skill = self.judges.get(jid)
            if skill is None:
                # Unregistered voters cannot self-assert a trusted tier.
                ignored_unverified += 1
                continue
            w = skill.effective_weight
            if w <= 0.0:
                ignored_unverified += 1
                continue
            if verdict == "cant_tell":
                continue

            sens = min(0.98, max(0.02, skill.sensitivity))
            spec = min(0.98, max(0.02, skill.specificity))
            lr = (sens / (1.0 - spec)) if verdict == "false_pass" else ((1.0 - sens) / spec)
            log_odds += w * math.log(lr)
            weighted_votes += 1

        posterior = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, log_odds))))
        if posterior >= self.upper_stop:
            decision, stopped = "false_pass", True
        elif posterior <= self.lower_stop:
            decision, stopped = "valid", True
        else:
            decision, stopped = "needs_more_votes", False

        return AdjudicationResult(
            episode_id=episode_id,
            posterior_false_pass=round(posterior, 6),
            decision=decision,
            stopped_early=stopped,
            weighted_votes=weighted_votes,
            ignored_unverified_votes=ignored_unverified,
            duplicate_votes_ignored=duplicate_votes,
        )


DawidSkeneAdjudicator = CalibratedBayesAdjudicator


# ---------------------------------------------------------------------------
# 3. Active Testing Estimator (Hajek Ratio + Linearization Variance)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StratumEstimate:
    stratum: str
    n_audited: int
    weighted_error_rate: float
    ci_low: float
    ci_high: float
    std_error: float


class ActiveTestingEstimator:
    """Self-normalized Hajek estimator with linearization variance and strict guards."""

    @staticmethod
    def estimate_stratum(
        stratum: str, observations: list[dict[str, Any]]
    ) -> StratumEstimate:
        if not observations:
            return StratumEstimate(stratum, 0, 0.0, 0.0, 1.0, 0.0)
        weights: list[float] = []
        ys: list[float] = []
        for obs in observations:
            is_err = obs.get("is_error")
            if not isinstance(is_err, bool):
                raise ValueError("is_error must be a boolean")
            pi = float(obs["inclusion_probability"])
            if not math.isfinite(pi) or pi <= 0.0 or pi > 1.0:
                raise ValueError(f"inclusion_probability must be finite in (0, 1], got {pi}")
            weights.append(1.0 / pi)
            ys.append(1.0 if is_err else 0.0)

        w_sum = sum(weights)
        p_hat = sum(w * y for w, y in zip(weights, ys)) / w_sum
        # Hajek linearization variance
        var = sum((w * (y - p_hat)) ** 2 for w, y in zip(weights, ys)) / (w_sum * w_sum)
        se = math.sqrt(max(0.0, var))
        half = 1.959964 * se
        return StratumEstimate(
            stratum=stratum,
            n_audited=len(observations),
            weighted_error_rate=round(p_hat, 6),
            ci_low=round(max(0.0, p_hat - half), 6),
            ci_high=round(min(1.0, p_hat + half), 6),
            std_error=round(se, 6),
        )

    @classmethod
    def verified_net_score(
        cls,
        claimed_pass_rate: float,
        pass_observations: list[dict[str, Any]],
        fail_observations: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if not math.isfinite(claimed_pass_rate) or claimed_pass_rate < 0.0 or claimed_pass_rate > 1.0:
            raise ValueError(f"claimed_pass_rate must be finite in [0, 1], got {claimed_pass_rate}")
        pass_est = cls.estimate_stratum("PASS", pass_observations)
        fail_est = cls.estimate_stratum("FAIL", fail_observations)
        if pass_est.n_audited == 0 or fail_est.n_audited == 0:
            missing = "PASS" if pass_est.n_audited == 0 else "FAIL"
            return {
                "claimed_pass_rate": round(claimed_pass_rate, 6),
                "verified_net_score": None,
                "verified_net_ci_95": None,
                "pass_false_pass_rate": asdict(pass_est),
                "fail_false_rejection_rate": asdict(fail_est),
                "note": f"{missing} stratum unaudited; net verified score requires both PASS and FAIL audits.",
            }
        net = (
            claimed_pass_rate * (1.0 - pass_est.weighted_error_rate)
            + (1.0 - claimed_pass_rate) * fail_est.weighted_error_rate
        )
        net_se = math.sqrt(
            (claimed_pass_rate * pass_est.std_error) ** 2
            + ((1.0 - claimed_pass_rate) * fail_est.std_error) ** 2
        )
        ci_low = round(max(0.0, net - 1.959964 * net_se), 6)
        ci_high = round(min(1.0, net + 1.959964 * net_se), 6)
        return {
            "claimed_pass_rate": round(claimed_pass_rate, 6),
            "verified_net_score": round(max(0.0, min(1.0, net)), 6),
            "verified_net_ci_95": [ci_low, ci_high],
            "pass_false_pass_rate": asdict(pass_est),
            "fail_false_rejection_rate": asdict(fail_est),
            "note": "Both PASS and FAIL strata audited via recorded inclusion probabilities.",
        }


# ---------------------------------------------------------------------------
# 4. Zero-Copy Multi-Tenant EvidenceStore (Strict Model C Isolation)
# ---------------------------------------------------------------------------


REDISTRIBUTABLE_LICENSES = frozenset(
    {"MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "CC-BY-4.0", "CC0-1.0"}
)


@dataclass(frozen=True)
class EvidenceReference:
    source: str
    revision: str
    archive_member: str
    sha256: str
    license: str
    ext: str = "webp"
    tenant_id: str | None = None
    materialized_key: str | None = None


class EvidenceStore:
    """Zero-copy manifest + strict regex-validated tenant-isolated CAS keys."""

    def __init__(self) -> None:
        self._refs: dict[tuple[str | None, str], EvidenceReference] = {}

    @staticmethod
    def can_redistribute(license_id: str) -> bool:
        return license_id in REDISTRIBUTABLE_LICENSES

    @staticmethod
    def object_key(sha256: str, ext: str = "webp", tenant_id: str | None = None) -> str:
        digest = sha256.lower()
        if not SHA256_RE.match(digest):
            raise ValueError(f"Invalid sha256 digest: {sha256!r}")
        clean_ext = ext.lstrip(".").lower()
        if not EXT_RE.match(clean_ext):
            raise ValueError(f"Invalid file extension: {ext!r}")
        if tenant_id is not None:
            if not TENANT_ID_RE.match(tenant_id):
                raise ValueError(f"Invalid tenant_id (must match {TENANT_ID_RE.pattern}): {tenant_id!r}")
            return f"tenants/{tenant_id}/cas/sha256/{digest[:2]}/{digest[2:4]}/{digest}.{clean_ext}"
        return f"public/cas/sha256/{digest[:2]}/{digest[2:4]}/{digest}.{clean_ext}"

    def register_reference(
        self,
        *,
        source: str,
        revision: str,
        archive_member: str,
        sha256: str,
        license: str = "restricted",
        ext: str = "webp",
        tenant_id: str | None = None,
        materialize: bool = False,
    ) -> EvidenceReference:
        if tenant_id is not None and not TENANT_ID_RE.match(tenant_id):
            raise ValueError(f"Invalid tenant_id: {tenant_id!r}")
        if materialize and tenant_id is None and not self.can_redistribute(license):
            raise PermissionError(
                f"License '{license}' is reference-only and cannot be mirrored into public R2."
            )
        mat_key = self.object_key(sha256, ext=ext, tenant_id=tenant_id) if materialize else None
        ref = EvidenceReference(
            source=source,
            revision=revision,
            archive_member=archive_member,
            sha256=sha256.lower(),
            license=license,
            ext=ext.lstrip(".").lower(),
            tenant_id=tenant_id,
            materialized_key=mat_key,
        )
        self._refs[(tenant_id, ref.sha256)] = ref
        return ref


# ---------------------------------------------------------------------------
# 5. Multi-Benchmark + ATIF v1/v2 Adapter Registry
# ---------------------------------------------------------------------------


SUPPORTED_BENCHMARKS = (
    "osworld",
    "harbor_atif_v1",
    "harbor_atif_v2",
    "swe_bench",
    "webarena",
    "workarena",
    "appworld",
    "androidworld",
    "gaia",
    "tau_bench",
)


@dataclass(frozen=True)
class CanonicalEpisode:
    schema_version: str
    benchmark: str
    task_id: str
    run_id: str
    instruction: str
    official_verdict: str | None
    evidence_flags: dict[str, Any]
    source_manifest: dict[str, Any]
    episode_digest: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_verdict(score: Any, resolved: Any = None) -> str | None:
    if score is None and resolved is not None:
        if not isinstance(resolved, bool):
            raise ValueError(f"resolved must be a boolean, got {resolved!r}")
        return "PASS" if resolved else "FAIL"
    if score is None:
        return None
    if isinstance(score, bool):
        return "PASS" if score else "FAIL"
    try:
        val = float(score)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid numeric score: {score!r}") from exc
    if not math.isfinite(val):
        raise ValueError(f"Non-finite score: {score!r}")
    return "PASS" if val >= 1.0 else "FAIL"


class AdapterRegistry:
    """Normalizes 9+ benchmarks and Harbor/ATIF v1 & v2 into canonical episode records."""

    @staticmethod
    def normalize(benchmark: str, raw: dict[str, Any]) -> CanonicalEpisode:
        key = benchmark.lower().strip()
        if key not in SUPPORTED_BENCHMARKS:
            raise ValueError(f"Unsupported benchmark adapter: {benchmark}")

        task_id = str(raw.get("task_id") or raw.get("instance_id") or raw.get("trial_id") or raw.get("id") or "").strip()
        if not task_id:
            raise ValueError("Missing required task_id")
        run_id = str(raw.get("session_id") or raw.get("run_id") or raw.get("trajectory_id") or "").strip()
        if not run_id:
            raise ValueError("Missing required run_id / session_id / trajectory_id")

        instruction = str(raw.get("instruction") or raw.get("problem_statement") or raw.get("question") or raw.get("prompt") or "")
        # Default unknown license strictly to "restricted" (never invent MIT).
        license_id = str(raw.get("license") or "restricted")

        if key == "harbor_atif_v2":
            official = _parse_verdict(raw.get("reward"))
            steps = raw.get("steps") or []
            flags = {
                "has_reopen": bool(raw.get("final_state_bundle")),
                "has_screenshots": any(isinstance(s, dict) and s.get("observation_image") for s in steps),
                "has_action_log": bool(steps),
                "license": license_id,
                "atif_version": "2.0",
            }
        else:
            official = _parse_verdict(raw.get("score"), raw.get("resolved"))
            flags = {
                "has_reopen": bool(raw.get("reopen_evidence") or raw.get("final_state_bundle")),
                "has_screenshots": bool(raw.get("screenshots") or raw.get("end_screenshot_sha256")),
                "has_action_log": bool(raw.get("traj") or raw.get("actions") or raw.get("patch")),
                "license": license_id,
            }

        manifest = {
            "source": str(raw.get("source") or key),
            "revision": str(raw.get("revision") or "unpinned"),
            "archive_member": str(raw.get("archive_member") or ""),
        }
        core = {
            "benchmark": key,
            "task_id": task_id,
            "run_id": run_id,
            "instruction": instruction,
            "official_verdict": official,
            "source_manifest": manifest,
        }
        digest = sha256_hex(canonical_json_bytes(core))
        return CanonicalEpisode(
            schema_version="commons.episode/1.0",
            benchmark=key,
            task_id=task_id,
            run_id=run_id,
            instruction=instruction,
            official_verdict=official,
            evidence_flags=flags,
            source_manifest=manifest,
            episode_digest=digest,
        )
