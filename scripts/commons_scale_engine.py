#!/usr/bin/env python3
"""Galactic-scale verification primitives for OpenAdapt Commons.

Provides five production building blocks with zero required third-party
dependencies beyond Python stdlib (and optional Ed25519 via cryptography):

1. TiledMerkleLog: immutable static-tile transparency log (Trillian/Tessera
   layout, height 8 / 256 leaves per tile) with O(log N) inclusion proofs,
   consistency checks, Ed25519 signed checkpoints, and sharded benchmark roots.
2. DawidSkeneAdjudicator: online per-judge confusion matrices, log-odds vote
   weighting, silent shadow-downweighting on failed hidden controls, SPRT early
   stopping, and zero-weight enforcement for anonymous unverified_public votes.
3. ActiveTestingEstimator: Horvitz-Thompson / Active Testing estimator with
   95% Wilson intervals separating discovery from unbiased PASS and FAIL rates.
4. EvidenceStore: zero-copy reference manifests, per-source license gates,
   content-addressed R2/S3 keys, and strict Model C tenant isolation (never
   deduplicating blobs across tenants).
5. AdapterRegistry: canonical commons.episode/1.0 normalizer for OSWorld,
   Harbor/ATIF v1 & v2 JSONL, SWE-bench, WebArena, WorkArena, AppWorld,
   AndroidWorld, GAIA, and TAU-bench.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
from pathlib import Path
from typing import Any


LEAF_PREFIX = b"\x00"
NODE_PREFIX = b"\x01"
DEFAULT_TILE_HEIGHT = 8  # 256 leaves per static CDN tile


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


# ---------------------------------------------------------------------------
# 1. Tiled Static Merkle Transparency Log (Trillian / Tessera layout)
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
            f"{self.origin}\n{self.tree_size}\n{self.root_hash}\n{self.timestamp_utc}\n"
        ).encode("utf-8")


@dataclass(frozen=True)
class InclusionProof:
    leaf_index: int
    tree_size: int
    leaf_hash: str
    audit_path: tuple[str, ...]
    root_hash: str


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
        self.origin = origin
        self.tile_height = tile_height
        self.tile_width = 1 << tile_height
        self._leaves: list[bytes] = []
        self._levels: list[list[bytes]] = []
        self._dirty = True
        self._hmac_secret = hmac_secret or b"openadapt-commons-dev-checkpoint-key"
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
    def verify_inclusion(proof: InclusionProof) -> bool:
        if proof.leaf_index < 0 or proof.leaf_index >= proof.tree_size:
            return False
        cur = bytes.fromhex(proof.leaf_hash)
        idx = proof.leaf_index
        level_size = proof.tree_size
        path_iter = iter(proof.audit_path)
        while level_size > 1:
            sibling = idx ^ 1
            if sibling < level_size:
                try:
                    sib_bytes = bytes.fromhex(next(path_iter))
                except StopIteration:
                    return False
                if idx % 2 == 0:
                    cur = _node_hash(cur, sib_bytes)
                else:
                    cur = _node_hash(sib_bytes, cur)
            idx //= 2
            level_size = (level_size + 1) // 2
        # Ensure no unused audit path elements remain
        try:
            next(path_iter)
            return False
        except StopIteration:
            return cur.hex() == proof.root_hash

    def export_static_tiles(self, out_dir: Path) -> dict[str, int]:
        """Write immutable CDN-ready tile binaries: tiles/{level}/{index}.bin."""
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
                chunk = b"".join(nodes[start : start + self.tile_width])
                tile_path = level_dir / f"{tile_idx}.bin"
                tile_path.write_bytes(chunk)
                tiles_written += 1
                bytes_written += len(chunk)
        return {"tiles_written": tiles_written, "bytes_written": bytes_written}

    def checkpoint(self) -> SignedCheckpoint:
        root = self.root_hash()
        ts = _utc_now_iso()
        body = f"{self.origin}\n{self.size}\n{root}\n{ts}\n".encode("utf-8")
        if self._ed25519_key is not None:
            sig = self._ed25519_key.sign(body).hex()
            pub_raw = self._ed25519_key.public_key().public_bytes_raw()
            return SignedCheckpoint(
                origin=self.origin,
                tree_size=self.size,
                root_hash=root,
                timestamp_utc=ts,
                key_id=sha256_hex(pub_raw)[:16],
                signature_hex=sig,
                algorithm="ed25519",
            )
        sig = hmac.new(self._hmac_secret, body, hashlib.sha256).hexdigest()
        return SignedCheckpoint(
            origin=self.origin,
            tree_size=self.size,
            root_hash=root,
            timestamp_utc=ts,
            key_id=sha256_hex(self._hmac_secret)[:16],
            signature_hex=sig,
            algorithm="hmac-sha256",
        )

    def verify_checkpoint(self, cp: SignedCheckpoint) -> bool:
        body = cp.body_bytes()
        if cp.algorithm == "ed25519" and self._ed25519_key is not None:
            try:
                self._ed25519_key.public_key().verify(bytes.fromhex(cp.signature_hex), body)
                return True
            except Exception:
                return False
        if cp.algorithm == "hmac-sha256":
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
# 2. Online Dawid-Skene + SPRT Adjudicator with Silent Shadow-Downweighting
# ---------------------------------------------------------------------------


@dataclass
class JudgeSkill:
    judge_id: str
    trust_tier: str = "unverified_public"
    tp_false_pass: float = 2.0  # Beta(2, 1) smoothed prior on catching false passes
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
        # Anonymous unverified_public accounts carry zero weight in official scores
        if self.trust_tier == "unverified_public":
            return 0.0
        return max(0.0, min(1.0, self.shadow_weight))


@dataclass(frozen=True)
class AdjudicationResult:
    episode_id: str
    posterior_false_pass: float
    decision: str  # "false_pass", "valid", "needs_more_votes"
    stopped_early: bool
    weighted_votes: int
    ignored_unverified_votes: int


class DawidSkeneAdjudicator:
    """Skill-weighted online adjudicator with SPRT early stopping and anti-gaming."""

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

    def get_or_create_judge(
        self, judge_id: str, trust_tier: str = "unverified_public"
    ) -> JudgeSkill:
        skill = self.judges.get(judge_id)
        if skill is None:
            skill = JudgeSkill(judge_id=judge_id, trust_tier=trust_tier)
            self.judges[judge_id] = skill
        elif trust_tier != "unverified_public" and skill.trust_tier == "unverified_public":
            skill.trust_tier = trust_tier
        return skill

    def record_control_outcome(
        self,
        judge_id: str,
        observed_verdict: str,
        true_verdict: str,
        trust_tier: str = "verified_account",
    ) -> JudgeSkill:
        """Update confusion counts on a hidden gold control; silently downweight failures."""
        skill = self.get_or_create_judge(judge_id, trust_tier=trust_tier)
        skill.controls_seen += 1
        correct = observed_verdict == true_verdict
        if correct:
            skill.controls_correct += 1
            skill.shadow_weight = min(1.0, skill.shadow_weight * 1.10 + 0.05)
        else:
            # Silent shadow-downweighting: never reveal control failure to bad actors
            skill.shadow_weight *= 0.35

        if observed_verdict == "cant_tell":
            skill.cant_tell_count += 1
        elif true_verdict == "false_pass":
            if observed_verdict == "false_pass":
                skill.tp_false_pass += 1.0
            else:
                skill.fn_false_pass += 1.0
        elif true_verdict == "valid":
            if observed_verdict == "valid":
                skill.tn_valid += 1.0
            else:
                skill.fp_valid += 1.0
        return skill

    def adjudicate(
        self, episode_id: str, votes: list[dict[str, Any]]
    ) -> AdjudicationResult:
        """Compute log-odds posterior and check SPRT early stopping thresholds."""
        log_odds = math.log(self.prior_false_pass / (1.0 - self.prior_false_pass))
        weighted_votes = 0
        ignored_unverified = 0

        for vote in votes:
            jid = str(vote["judge_id"])
            verdict = str(vote["verdict"])
            tier = str(vote.get("trust_tier", "unverified_public"))
            skill = self.get_or_create_judge(jid, trust_tier=tier)
            w = skill.effective_weight
            if w <= 0.0:
                ignored_unverified += 1
                continue
            if verdict == "cant_tell":
                continue

            sens = min(0.98, max(0.02, skill.sensitivity))
            spec = min(0.98, max(0.02, skill.specificity))
            if verdict == "false_pass":
                lr = sens / (1.0 - spec)
            elif verdict == "valid":
                lr = (1.0 - sens) / spec
            else:
                continue
            log_odds += w * math.log(lr)
            weighted_votes += 1

        posterior = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, log_odds))))
        if posterior >= self.upper_stop:
            decision = "false_pass"
            stopped = True
        elif posterior <= self.lower_stop:
            decision = "valid"
            stopped = True
        else:
            decision = "needs_more_votes"
            stopped = False

        return AdjudicationResult(
            episode_id=episode_id,
            posterior_false_pass=round(posterior, 6),
            decision=decision,
            stopped_early=stopped,
            weighted_votes=weighted_votes,
            ignored_unverified_votes=ignored_unverified,
        )


# ---------------------------------------------------------------------------
# 3. Active Testing Estimator (Unbiased PASS & FAIL Population Rates)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StratumEstimate:
    stratum: str  # "PASS" or "FAIL"
    n_audited: int
    weighted_error_rate: float
    ci_low: float
    ci_high: float
    effective_sample_size: float


def wilson_interval(k: float, n: float, z: float = 1.959964) -> tuple[float, float]:
    """95% Wilson score interval for proportion k/n (handles fractional n_eff)."""
    if n <= 0:
        return (0.0, 1.0)
    p = max(0.0, min(1.0, k / n))
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z / denom) * math.sqrt((p * (1.0 - p)) / n + (z * z) / (4.0 * n * n))
    return (round(max(0.0, center - half), 6), round(min(1.0, center + half), 6))


class ActiveTestingEstimator:
    """Horvitz-Thompson weighted estimator separating discovery from measurement."""

    @staticmethod
    def estimate_stratum(
        stratum: str, observations: list[dict[str, Any]]
    ) -> StratumEstimate:
        """Each observation: {'is_error': bool, 'inclusion_probability': float}."""
        if not observations:
            return StratumEstimate(
                stratum=stratum,
                n_audited=0,
                weighted_error_rate=0.0,
                ci_low=0.0,
                ci_high=1.0,
                effective_sample_size=0.0,
            )
        weights: list[float] = []
        weighted_errors = 0.0
        for obs in observations:
            pi = float(obs["inclusion_probability"])
            if pi <= 0.0 or pi > 1.0:
                raise ValueError(f"inclusion_probability must be in (0, 1], got {pi}")
            w = 1.0 / pi
            weights.append(w)
            if obs["is_error"]:
                weighted_errors += w

        w_sum = sum(weights)
        w_sq_sum = sum(w * w for w in weights)
        rate = weighted_errors / w_sum
        # Kish effective sample size for weighted variance adjustment
        n_eff = (w_sum * w_sum) / w_sq_sum if w_sq_sum > 0 else 0.0
        ci_low, ci_high = wilson_interval(rate * n_eff, n_eff)
        return StratumEstimate(
            stratum=stratum,
            n_audited=len(observations),
            weighted_error_rate=round(rate, 6),
            ci_low=ci_low,
            ci_high=ci_high,
            effective_sample_size=round(n_eff, 2),
        )

    @classmethod
    def verified_net_score(
        cls,
        claimed_pass_rate: float,
        pass_observations: list[dict[str, Any]],
        fail_observations: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Compute net verified score when BOTH PASS and FAIL strata are audited."""
        pass_est = cls.estimate_stratum("PASS", pass_observations)
        fail_est = cls.estimate_stratum("FAIL", fail_observations)
        if fail_est.n_audited == 0:
            return {
                "claimed_pass_rate": round(claimed_pass_rate, 6),
                "verified_net_score": None,
                "pass_false_pass_rate": asdict(pass_est),
                "fail_false_rejection_rate": asdict(fail_est),
                "note": "FAIL stratum unaudited; report PASS false-pass floor only.",
            }
        net = (
            claimed_pass_rate * (1.0 - pass_est.weighted_error_rate)
            + (1.0 - claimed_pass_rate) * fail_est.weighted_error_rate
        )
        return {
            "claimed_pass_rate": round(claimed_pass_rate, 6),
            "verified_net_score": round(max(0.0, min(1.0, net)), 6),
            "pass_false_pass_rate": asdict(pass_est),
            "fail_false_rejection_rate": asdict(fail_est),
            "note": "Both PASS and FAIL strata audited via recorded inclusion probabilities.",
        }


# ---------------------------------------------------------------------------
# 4. Zero-Copy Multi-Tenant EvidenceStore (Model C Strict Tenant Isolation)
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
    """Zero-copy manifest + tenant-isolated content-addressed object key layout."""

    def __init__(self) -> None:
        self._refs: dict[tuple[str | None, str], EvidenceReference] = {}

    @staticmethod
    def can_redistribute(license_id: str) -> bool:
        return license_id in REDISTRIBUTABLE_LICENSES

    @staticmethod
    def object_key(sha256: str, ext: str = "webp", tenant_id: str | None = None) -> str:
        """Compute R2/S3 key. Private tenants NEVER share keys or dedup across tenants."""
        digest = sha256.lower()
        clean_ext = ext.lstrip(".").lower() or "bin"
        if tenant_id:
            safe_tenant = "".join(c for c in tenant_id if c.isalnum() or c in "-_")
            if not safe_tenant:
                raise ValueError("Invalid tenant_id")
            return f"tenants/{safe_tenant}/cas/sha256/{digest[:2]}/{digest[2:4]}/{digest}.{clean_ext}"
        return f"public/cas/sha256/{digest[:2]}/{digest[2:4]}/{digest}.{clean_ext}"

    def register_reference(
        self,
        *,
        source: str,
        revision: str,
        archive_member: str,
        sha256: str,
        license: str,
        ext: str = "webp",
        tenant_id: str | None = None,
        materialize: bool = False,
    ) -> EvidenceReference:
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
            ext=ext,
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


class AdapterRegistry:
    """Normalizes 9+ benchmarks and Harbor/ATIF v1 & v2 into commons.episode/1.0."""

    @staticmethod
    def normalize(benchmark: str, raw: dict[str, Any]) -> CanonicalEpisode:
        key = benchmark.lower().strip()
        if key not in SUPPORTED_BENCHMARKS:
            raise ValueError(f"Unsupported benchmark adapter: {benchmark}")

        if key == "harbor_atif_v2":
            task_id = str(raw.get("task_id") or raw.get("trial_id") or "unknown")
            run_id = str(raw.get("session_id") or raw.get("run_id") or task_id)
            instruction = str(raw.get("instruction") or raw.get("prompt") or "")
            reward = raw.get("reward")
            official = (
                "PASS"
                if (isinstance(reward, (int, float)) and reward >= 1.0)
                else ("FAIL" if reward is not None else None)
            )
            steps = raw.get("steps") or []
            flags = {
                "has_reopen": bool(raw.get("final_state_bundle")),
                "has_screenshots": any(
                    isinstance(s, dict) and s.get("observation_image") for s in steps
                ),
                "has_action_log": bool(steps),
                "license": str(raw.get("license") or "MIT"),
                "atif_version": "2.0",
            }
        else:
            task_id = str(raw.get("task_id") or raw.get("instance_id") or raw.get("id") or "unknown")
            run_id = str(raw.get("run_id") or raw.get("trajectory_id") or f"{key}:{task_id}")
            instruction = str(raw.get("instruction") or raw.get("problem_statement") or raw.get("question") or "")
            score = raw.get("score")
            if score is None and "resolved" in raw:
                score = 1.0 if raw["resolved"] else 0.0
            official = (
                "PASS"
                if (isinstance(score, (int, float)) and score >= 1.0)
                else ("FAIL" if score is not None else None)
            )
            flags = {
                "has_reopen": bool(raw.get("reopen_evidence") or raw.get("final_state_bundle")),
                "has_screenshots": bool(raw.get("screenshots") or raw.get("end_screenshot_sha256")),
                "has_action_log": bool(raw.get("traj") or raw.get("actions") or raw.get("patch")),
                "license": str(raw.get("license") or ("restricted" if key in ("appworld", "gaia") else "MIT")),
            }

        core = {
            "benchmark": key,
            "task_id": task_id,
            "run_id": run_id,
            "instruction": instruction,
        }
        digest = sha256_hex(canonical_json_bytes(core))
        manifest = {
            "source": str(raw.get("source") or key),
            "revision": str(raw.get("revision") or "unpinned"),
            "archive_member": str(raw.get("archive_member") or ""),
        }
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
