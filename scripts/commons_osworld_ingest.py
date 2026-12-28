#!/usr/bin/env python3
"""Import OSWorld-Verified and Harbor trials into OpenAdapt Commons (Python 3.10+).

    python scripts/commons_osworld_ingest.py --zip-url URL --domains gimp chrome \
        --only-pass --limit 10 --random-seed 7 --out-dir export
    python scripts/commons_osworld_ingest.py --local-dir jobs --out-dir export

Read a ZIP by HTTP ranges or from disk, or scan an unpacked directory. The
output is a new or empty directory with episodes.jsonl and judgments.jsonl
in the format of scripts/commons_protocol.py. index.jsonl maps each trial
to its episode and judgment digests and the raw files under artifacts/.
Screenshots are stored once each as blobs/<sha256>.png (or .jpg, .webp, .gif),
and an episode names them by that path and digest. Paths are relative to the
export. Each digest is SHA-256, lowercase hex.

--limit draws a stratified random sample. It takes one matching trial from each
domain in turn, in an order fixed by --random-seed (default 0). The same seed
with a higher limit gives the same trials and more. Domains come from the
folder names, because reading them from every trace would mean downloading it.
Without --limit, all matching trials are written in path order.

OSWorld uses <model>/<domain>/<task>/{traj.jsonl,result.txt,step_*.png}.
Harbor uses agent/trajectory.json (ATIF v1) and verifier/reward.txt,
verifier/reward.json or the trial's result.json. Standalone ATIF files may
lack images or a verifier result. Never infer a score from agent messages.
Scores of at least 1 pass. Unscored ATIF runs have no official judgment.
If the source omits the instruction, the record labels it unavailable.
The protocol requires a timestamp. An unknown judgment time is encoded
as the Unix epoch with timestamp_source set to "unavailable".
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import operator
import os
import random
import re
import tempfile
import time
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import IncompleteRead
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Iterator
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from commons_protocol import Episode, Judgment, canonical_json, content_digest

OSWORLD_DATASET = "xlangai/ubuntu_osworld_verified_trajs"
MAX_MEMBER = 64 * 1024 * 1024
STEP = re.compile(r"step_(\d+)(?:_.*)?\.(?:png|jpe?g|webp)", re.I)


def _probability(value: float) -> None:
    if not 0 <= value <= 1:
        raise ValueError("probability must be in [0, 1]")


def _trials(n: int) -> None:
    if type(n) is not int or n < 1:
        raise ValueError("n must be a positive integer")


def best_of_n_false_pass_rate(fpr: float, n: int) -> float:
    """Probability of at least one false pass in n independent failures."""
    _probability(fpr)
    _trials(n)
    if n == 1 or fpr == 1:
        return fpr
    return -math.expm1(n * math.log1p(-fpr))


def rl_reward_precision(true_success_rate: float, fpr: float) -> float:
    """Fraction of rewards that are correct, assuming all successes earn one."""
    p = true_success_rate
    _probability(p)
    _probability(fpr)
    rewarded = p + (1 - p) * fpr
    if not rewarded:
        raise ValueError("precision is undefined when no rewards are issued")
    return p / rewarded


def clopper_pearson_upper(k: int, n: int, alpha: float = 0.05) -> float:
    """Upper endpoint of the equal-tailed, two-sided 1-alpha exact interval."""
    _trials(n)
    if type(k) is not int or not 0 <= k <= n:
        raise ValueError("k must be an integer in [0, n]")
    if not 0 < alpha < 1:
        raise ValueError("alpha must be in (0, 1)")
    if k == n:
        return 1.0
    log_tail = math.log(alpha) - math.log(2)
    if k == 0:
        return -math.expm1(log_tail / n)

    # Solve P_p(X <= k) = alpha/2. For p >= k/n the summands decrease
    # from k down to zero. Scale by P_p(X=k) to avoid underflow.
    log_choose = math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)
    lo, hi = k / n, 1.0
    while lo < (p := (lo + hi) / 2) < hi:
        term = total = 1.0
        for i in range(k, 0, -1):
            term *= i * (1 - p) / ((n - i + 1) * p)
            if total + term == total:
                break
            total += term
        log_cdf = (
            log_choose + k * math.log(p) + (n - k) * math.log1p(-p) + math.log(total)
        )
        if log_cdf > log_tail:
            lo = p
        else:
            hi = p
    return hi


class RangeFile(io.RawIOBase):
    """Seekable, read-only HTTP file for zipfile, with one cached window.

    Probe with a one-byte GET so redirects and servers without HEAD work.
    Never fall back to downloading the archive when a server ignores Range.
    """

    def __init__(self, url: str, *, timeout: float = 30, retries: int = 2):
        super().__init__()
        if not url.startswith(("http://", "https://")):
            raise ValueError("expected an HTTP(S) ZIP URL")
        if timeout <= 0 or retries < 0:
            raise ValueError("expected positive timeout and nonnegative retries")
        self.url = url
        self.timeout = timeout
        self.retries = retries
        self._pos = self._start = 0
        self._validator: str | None = None
        self._size = 0
        self._buffer = self._fetch(0, 0)

    def _read_range(self, response, start: int, end: int) -> bytes:
        if response.status != 206:
            raise OSError(f"expected HTTP 206 for Range, got {response.status}")
        h = response.headers
        match = re.fullmatch(
            rf"bytes {start}-{end}/(\d+)", h.get("Content-Range", ""), re.I
        )
        if not match or (size := int(match[1])) <= end:
            raise OSError("invalid Content-Range")
        if h.get("Content-Encoding", "identity").lower() != "identity":
            raise OSError("encoded HTTP range response")
        etag = h.get("ETag", "")
        validator = etag if etag.startswith('"') else h.get("Last-Modified")
        if self._size and (size != self._size or validator != self._validator):
            raise OSError("remote ZIP changed during read")
        expected = end - start + 1
        data = response.read(expected + 1)
        if len(data) > expected:
            raise OSError("overlong range response")
        if len(data) < expected:
            raise IncompleteRead(data, expected - len(data))
        self._size, self._validator = size, validator
        return data

    def _fetch(self, start: int, end: int) -> bytes:
        headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
        if self._validator:
            headers["If-Range"] = self._validator
        request = Request(self.url, headers=headers)
        for attempt in range(self.retries + 1):
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    return self._read_range(response, start, end)
            except HTTPError as exc:
                if exc.fp is not None:
                    exc.close()
                if (
                    exc.code not in (408, 429, 500, 502, 503, 504)
                    or attempt == self.retries
                ):
                    raise
            except (URLError, TimeoutError, ConnectionError, IncompleteRead) as exc:
                if attempt == self.retries:
                    raise OSError(f"failed to read bytes {start}-{end}: {exc}") from exc
            time.sleep(0.25 * 2**attempt)
        raise AssertionError("unreachable")

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        self._checkClosed()
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        self._checkClosed()
        offset = operator.index(offset)
        if whence == io.SEEK_CUR:
            offset += self._pos
        elif whence == io.SEEK_END:
            offset += self._size
        elif whence != io.SEEK_SET:
            raise ValueError("invalid whence")
        if offset < 0:
            raise OSError("negative seek position")
        self._pos = offset
        return offset

    def read(self, size: int = -1) -> bytes:
        self._checkClosed()
        size = -1 if size is None else operator.index(size)
        stop = self._size if size < 0 else min(self._pos + size, self._size)
        chunks = []
        while self._pos < stop:
            if not self._start <= self._pos < self._start + len(self._buffer):
                # Coalesce the local header, file name and small payload reads.
                length = min(max(65536, stop - self._pos), 4 * 1024 * 1024)
                end = min(self._pos + length, self._size)
                data = self._fetch(self._pos, end - 1)
                self._buffer, self._start = data, self._pos
            chunk = self._buffer[self._pos - self._start : stop - self._start]
            chunks.append(chunk)
            self._pos += len(chunk)
        return b"".join(chunks)

    def readinto(self, buffer) -> int:
        view = memoryview(buffer).cast("B")
        data = self.read(len(view))
        view[: len(data)] = data
        return len(data)


def _relative(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name:
        raise ValueError(f"unsafe input path {name!r}")
    return path


def _local_files(root: Path) -> Iterator[tuple[str, Path]]:
    if not root.is_dir():
        raise NotADirectoryError(str(root))

    def fail(exc: OSError) -> None:
        raise exc

    # Preserve the domain and task when given just one domain or trial.
    base = root
    if (root / "traj.jsonl").is_file():
        base = root.parent.parent
    elif any(root.glob("*/traj.jsonl")):
        base = root.parent
    for folder, _, files in os.walk(root, onerror=fail):
        for name in files:
            path = Path(folder) / name
            if not path.is_symlink() and path.is_file():
                yield path.relative_to(base).as_posix(), path


class _Source:
    """Index names once. Open only selected files, never extract ZIP paths."""

    def __init__(self, source: Path | zipfile.ZipFile):
        self.files: dict[PurePosixPath, Path | zipfile.ZipInfo] = {}
        self.images: dict[PurePosixPath, list[tuple[int, PurePosixPath]]] = {}
        self.zip = source if isinstance(source, zipfile.ZipFile) else None
        if isinstance(source, Path):
            entries = _local_files(source)
        else:
            entries = ((i.filename, i) for i in source.infolist() if not i.is_dir())
        for name, entry in entries:
            path = _relative(name)
            if path in self.files:
                raise ValueError(f"duplicate input file {path}")
            self.files[path] = entry
            if match := STEP.fullmatch(path.name):
                self.images.setdefault(path.parent, []).append((int(match[1]), path))

    def read(self, path: PurePosixPath, limit: int = MAX_MEMBER) -> bytes:
        entry = self.files.get(path)
        if entry is None:
            raise ValueError(f"missing file {path}")
        if isinstance(entry, Path):
            stream = entry.open("rb")
        else:
            if entry.file_size > limit:
                raise ValueError(f"oversized file {path}")
            assert self.zip is not None
            stream = self.zip.open(entry)
        with stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"oversized file {path}")
        if not data:
            raise ValueError(f"empty file {path}")
        return data

    def screenshots(self, folder: PurePosixPath) -> list[PurePosixPath]:
        return [path for _, path in sorted(self.images.get(folder, []))]


def _store(out: Path, source: PurePosixPath, relative: Path, data: bytes) -> dict:
    dest = out / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        dest.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    return {"source": str(source), "path": relative.as_posix(), "sha256": digest}


def _artifact(out: Path, source: PurePosixPath, name: str, data: bytes) -> dict:
    digest = hashlib.sha256(data).hexdigest()
    return _store(out, source, Path("artifacts", digest, name), data)


def _screenshot(
    out: Path, artifacts: dict, label: str, path: PurePosixPath, data: bytes
) -> dict:
    """Store the image once by digest. Return the reference for the episode."""
    suffix = path.suffix.lower()
    blob = Path("blobs", hashlib.sha256(data).hexdigest() + suffix)
    artifacts[label] = _store(out, path, blob, data)
    return {
        "media_type": "image/" + ("jpeg" if suffix == ".jpg" else suffix[1:]),
        "sha256": artifacts[label]["sha256"],
        "path": artifacts[label]["path"],
    }


def _episode(
    meta: dict, steps: list[dict], start: dict | None, end: dict | None
) -> Episode:
    instruction = meta["instruction"]
    if not isinstance(instruction, str) or not instruction.strip():
        instruction = (
            f"[Instruction unavailable for {meta['benchmark']} task {meta['task_id']}]"
        )
    return Episode(
        instruction=instruction,
        start_state={
            "domain": meta["domain"],
            "task_id": meta["task_id"],
            "screenshot": start,
        },
        end_state={"screenshot": end},
        environment_image={"benchmark": meta["benchmark"], "image_digest": None},
        trajectory=steps,
        reopen_evidence=None,
    )


def _judgment(
    meta: dict, score: float, result_sha256: str, finished_at: str | None
) -> Judgment:
    # Identify the imported scoring rule. The evaluator code is not in the export.
    judge = {
        "source": "official_benchmark",
        "benchmark": meta["benchmark"],
        "domain": meta["domain"],
        "task_id": meta["task_id"],
        "pass_threshold": 1.0,
        "evaluator_digest": None,
    }
    timestamp, origin = "1970-01-01T00:00:00Z", "unavailable"
    if finished_at is not None and not isinstance(finished_at, str):
        raise ValueError("invalid finished_at in result.json")
    if finished_at:
        finished = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
        if finished.tzinfo is not None:
            timestamp = finished.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            origin = "result.json:finished_at"
    return Judgment(
        episode_digest=meta["episode_digest"],
        judge_digest=content_digest(judge),
        judge_kind="code",
        verdict="right" if score >= judge["pass_threshold"] else "wrong",
        score=score,
        evidence={
            **judge,
            "result_sha256": result_sha256,
            "timestamp_source": origin,
        },
        timestamp_utc=timestamp,
    )


def _object(data: bytes, path: PurePosixPath) -> dict:
    try:
        value = json.loads(data)
    except ValueError as exc:
        raise ValueError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object in {path}")
    return value


def _score(value: Any, path: PurePosixPath) -> float:
    if isinstance(value, dict):
        if "reward" in value:
            value = value["reward"]
        elif len(value) == 1:
            (value,) = value.values()
    if isinstance(value, (bool, str)):
        raise ValueError(f"invalid score in {path}")
    try:
        score = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid score in {path}") from exc
    if not math.isfinite(score):
        raise ValueError(f"invalid score in {path}")
    return score


def _harbor_result(
    src: _Source, folder: PurePosixPath
) -> tuple[dict, PurePosixPath | None, bytes, float | None]:
    """Use the trial's verifier, never intermediate rewards from ATIF steps."""
    result = folder / "result.json"
    raw = src.read(result) if result in src.files else b""
    trial = _object(raw, result) if raw else {}
    for name in (
        "verifier/reward.json",
        "verifier/reward.txt",
        "result.txt",
        "reward.txt",
    ):
        path = folder / name
        if path in src.files:
            data = src.read(path, 65536)
            value = json.loads(data) if name.endswith(".json") else data
            return trial, path, data, _score(value, path)
    verifier = trial.get("verifier_result") or {}
    rewards = verifier.get("rewards") or {}
    if rewards:
        return trial, result, raw, _score(rewards, result)
    return trial, None, b"", None


def _atif_images(steps: list[dict], folder: PurePosixPath) -> list[PurePosixPath]:
    """Read image references in message and observation order, without fetching URLs."""
    images = []
    for step in steps:
        observation = step.get("observation") or {}
        contents = [step.get("message")]
        contents.extend(r.get("content") for r in observation.get("results", []))
        for content in contents:
            if not isinstance(content, list):
                continue
            for part in content:
                if part.get("type") == "image":
                    path = _relative(part["source"]["path"])
                    if path.suffix.lower() not in {
                        ".png",
                        ".jpg",
                        ".jpeg",
                        ".webp",
                        ".gif",
                    }:
                        raise ValueError(f"unsupported image extension in {path}")
                    images.append(folder / path)
    return images


def _instruction(steps: list[dict]) -> str | None:
    for step in steps:
        if step.get("source") == "user":
            message = step.get("message")
            if isinstance(message, str):
                return message
            if isinstance(message, list):
                return (
                    "\n".join(p["text"] for p in message if p.get("type") == "text")
                    or None
                )
    return None


@dataclass
class _Trial:
    metadata: dict
    raw_trace: bytes
    steps: list[dict]
    images: list[PurePosixPath]
    result: PurePosixPath | None
    raw_result: bytes
    score: float | None
    finished_at: str | None = None


def _osworld(
    src: _Source, trace: PurePosixPath, domains: set[str], only_pass: bool
) -> _Trial | None:
    folder = trace.parent
    domain = folder.parent.name
    if domains and domain not in domains:
        return None
    result = folder / "result.txt"
    raw_result = src.read(result, 1024)
    score = _score(raw_result, result)
    if not 0 <= score <= 1:
        raise ValueError(f"invalid OSWorld score in {result}")
    if only_pass and score < 1:
        return None
    images = src.screenshots(folder)
    if not images:
        raise ValueError(f"no step screenshots in {folder}")
    raw_trace = src.read(trace)
    steps = [_object(line, trace) for line in raw_trace.splitlines() if line.strip()]
    if not steps:
        raise ValueError(f"no steps in {trace}")
    metadata = {
        "benchmark": "OSWorld-Verified",
        "dataset": OSWORLD_DATASET,
        "license": "MIT",
        "task_id": folder.name,
        "domain": domain,
        "model": folder.parent.parent.name or None,
        "instruction": steps[0].get("instruction"),
    }
    return _Trial(metadata, raw_trace, steps, images, result, raw_result, score)


def _harbor(
    src: _Source, trace: PurePosixPath, domains: set[str], only_pass: bool
) -> _Trial | None:
    folder = trace.parent
    trial_root = folder.parent if folder.name == "agent" else folder
    trial, result, raw_result, score = _harbor_result(src, trial_root)
    if only_pass and (score is None or score < 1):
        return None
    raw_trace = src.read(trace)
    atif = _object(raw_trace, trace)
    steps = atif.get("steps")
    if (
        not isinstance(steps, list)
        or not steps
        or not all(isinstance(s, dict) for s in steps)
    ):
        raise ValueError(f"expected ATIF steps in {trace}")
    extra = atif.get("extra") or {}
    domain = extra.get("domain") or trial_root.parent.name or "harbor"
    if domains and domain not in domains:
        return None
    agent = atif.get("agent") or {}
    metadata = {
        "benchmark": "Harbor",
        "task_id": trial.get("task_name")
        or extra.get("task_id")
        or trial_root.name
        or atif.get("session_id"),
        "domain": domain,
        "model": agent.get("model_name") or agent.get("name"),
        "instruction": _instruction(steps),
    }
    images = _atif_images(steps, folder)
    if not images:
        for parent in (
            folder,
            folder / "images",
            folder / "screenshots",
            trial_root,
        ):
            images = src.screenshots(parent)
            if images:
                break
    return _Trial(
        metadata,
        raw_trace,
        steps,
        images,
        result,
        raw_result,
        score,
        trial.get("finished_at"),
    )


def _import_trial(
    src: _Source, trace: PurePosixPath, out: Path, domains: set[str], only_pass: bool
) -> tuple[Episode, Judgment | None, dict] | None:
    load = _osworld if trace.name == "traj.jsonl" else _harbor
    try:
        trial = load(src, trace, domains, only_pass)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid trial {trace}: {exc}") from exc
    if trial is None:
        return None

    metadata = trial.metadata
    images = trial.images
    artifacts = {"trajectory": _artifact(out, trace, trace.name, trial.raw_trace)}
    start = end = None
    if images:
        first, last = images[0], images[-1]
        data = src.read(first)
        start = _screenshot(out, artifacts, "start", first, data)
        end = _screenshot(
            out, artifacts, "end", last, data if first == last else src.read(last)
        )

    episode = _episode(metadata, trial.steps, start, end)
    metadata.update(
        step_count=len(trial.steps),
        artifacts=artifacts,
        episode_digest=episode.episode_digest,
        judgment_digest=None,
    )
    judgment = None
    if trial.result is not None and trial.score is not None:
        artifacts["result"] = _artifact(
            out, trial.result, trial.result.name, trial.raw_result
        )
        judgment = _judgment(
            metadata, trial.score, artifacts["result"]["sha256"], trial.finished_at
        )
        metadata["judgment_digest"] = judgment.judgment_digest
    return episode, judgment, metadata


def _path_domain(trace: PurePosixPath) -> str:
    """The domain folder: <domain>/<trial>/traj.jsonl or .../agent/trajectory.json."""
    trial = trace.parent
    if trace.name != "traj.jsonl" and trial.name == "agent":
        trial = trial.parent
    return trial.parent.name


def _stratified(
    traces: Iterable[PurePosixPath], load: Callable[[PurePosixPath], Any], seed: int
) -> Iterator[Any]:
    """Yield one loaded trial per domain in turn. Skip those that load as None.

    Each domain has its own random order, so adding a domain does not change
    which trials another one gives.
    """
    groups: dict[str, list[PurePosixPath]] = {}
    for trace in sorted(traces):
        groups.setdefault(_path_domain(trace), []).append(trace)
    # Shuffle the domains too, or a low limit would favor the start of the alphabet.
    names = sorted(groups)
    random.Random(seed).shuffle(names)
    for name in names:
        random.Random(f"{seed}/{name}").shuffle(groups[name])
    pending = [
        (item for item in map(load, groups[name]) if item is not None) for name in names
    ]
    while pending:
        remaining = []
        for source in pending:
            if (item := next(source, None)) is not None:
                yield item
                remaining.append(source)
        pending = remaining


def ingest(
    out_dir: Path,
    *,
    zip_url: str | Path | None = None,
    local_dir: Path | None = None,
    domains: Iterable[str] = (),
    limit: int | None = None,
    only_pass: bool = False,
    random_seed: int = 0,
) -> int:
    """Write a complete export or leave the destination untouched. Return episode count.

    random_seed picks the sample when there is a limit. It has no other effect.
    """
    if (zip_url is None) == (local_dir is None):
        raise ValueError("provide exactly one of zip_url and local_dir")
    if limit is not None and (type(limit) is not int or limit < 0):
        raise ValueError("limit must be a nonnegative integer")
    if type(random_seed) is not int:
        raise ValueError("random_seed must be an integer")
    out_dir = Path(out_dir)
    if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
        raise FileExistsError(f"output must be a new or empty directory: {out_dir}")
    if isinstance(domains, str):
        domains = [domains]
    wanted = {d.strip() for arg in domains for d in arg.split(",") if d.strip()}
    count = 0
    with ExitStack() as stack:
        if local_dir is not None:
            src = _Source(Path(local_dir).resolve())
        else:
            assert zip_url is not None
            archive: str | Path | RangeFile = zip_url
            if isinstance(zip_url, str) and zip_url.startswith(("http://", "https://")):
                archive = stack.enter_context(RangeFile(zip_url))
            src = _Source(stack.enter_context(zipfile.ZipFile(archive)))

        traces = sorted(
            p
            for p in src.files
            if p.name in {"traj.jsonl", "trajectory.json", "atif.json"}
        )
        if not traces:
            raise ValueError("no OSWorld or ATIF trajectories found")
        out_dir.parent.mkdir(parents=True, exist_ok=True)
        stage = Path(
            stack.enter_context(tempfile.TemporaryDirectory(dir=out_dir.parent))
        )
        with (
            (stage / "episodes.jsonl").open("wb") as episodes,
            (stage / "judgments.jsonl").open("wb") as judgments,
            (stage / "index.jsonl").open("wb") as index,
        ):

            def load(trace: PurePosixPath):
                return _import_trial(src, trace, stage, wanted, only_pass)

            trials = (
                (item for item in map(load, traces) if item is not None)
                if limit is None
                else islice(_stratified(traces, load, random_seed), limit)
            )
            for episode, judgment, metadata in trials:
                episodes.write(canonical_json(episode.to_dict()) + b"\n")
                if judgment is not None:
                    judgments.write(canonical_json(judgment.to_dict()) + b"\n")
                index.write(canonical_json(metadata) + b"\n")
                count += 1
        stage.replace(out_dir)
    return count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Import OSWorld-Verified or Harbor/ATIF trials."
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--zip-url", help="HTTP(S) range URL or local ZIP path")
    source.add_argument("--local-dir", type=Path, help="unpacked folder of trials")
    parser.add_argument(
        "--domains",
        nargs="+",
        default=[],
        help="space- or comma-separated domain names",
    )
    parser.add_argument(
        "--limit", type=int, help="sample at most this many, spread across domains"
    )
    parser.add_argument(
        "--random-seed", type=int, default=0, help="seed for --limit (default 0)"
    )
    parser.add_argument(
        "--only-pass", action="store_true", help="keep only scores of at least 1"
    )
    parser.add_argument(
        "--out-dir", type=Path, required=True, help="new or empty output directory"
    )
    args = parser.parse_args(argv)
    try:
        count = ingest(**vars(args))
    except (
        OSError,
        ValueError,
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        RuntimeError,
    ) as exc:
        parser.error(str(exc))
    print(f"Wrote {count} episode{'s' if count != 1 else ''} to {args.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
