"""Offline regression tests for the Commons OSWorld and ATIF importer."""

from __future__ import annotations

import hashlib
import io
import json
import re
import sys
import zipfile
from pathlib import Path
from urllib.error import HTTPError

import pytest

HERE = Path(__file__).resolve().parent
SCRIPTS = (
    HERE if (HERE / "commons_osworld_ingest.py").exists() else HERE.parent / "scripts"
)
sys.path.insert(0, str(SCRIPTS))
import commons_osworld_ingest as ingest  # noqa: E402
import commons_protocol as protocol  # noqa: E402

sys.path.pop(0)

WRITER = "run/pyautogui/screenshot/model/libreoffice_writer/writer-01"
URL = "https://example.invalid/archive.zip"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected network request")

    monkeypatch.setattr(ingest, "urlopen", unexpected)


def osworld(score=b"1.0\n", steps=(10, 13, 1, 9)):
    data = {
        "traj.jsonl": b"".join(
            json.dumps({"step_num": i, "instruction": "Copy the café menu"}).encode()
            + b"\n"
            for i in sorted(steps)
        ),
        "result.txt": score,
        "preview.png": b"not a step",
        "step_bad.png": b"ignore",
    }
    for i in steps:
        data[f"step_{i}_20250725@010032.png"] = f"frame {i}".encode()
    return data


def write_trial(root, files, folder=WRITER):
    for name, data in files.items():
        path = root / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root / folder


def make_zip(root, path):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for item in sorted(root.rglob("*"), reverse=True):
            if item.is_file():
                archive.write(item, item.relative_to(root))
    return path


def rows(out, name):
    return [
        json.loads(line) for line in (out / f"{name}.jsonl").read_bytes().splitlines()
    ]


def digest(value):
    data = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(data).hexdigest()


def assert_protocol(episode, judgment, index):
    fields = {
        "instruction",
        "start_state",
        "end_state",
        "environment_image",
        "trajectory",
        "reopen_evidence",
    }
    identity = {"schema_version": "commons.episode/1.0"}
    for name in fields:
        identity[name + "_digest"] = digest(episode[name])
        assert episode[name + "_digest"] == identity[name + "_digest"]
    assert episode.keys() == fields | identity.keys() | {"episode_digest"}
    assert episode["schema_version"] == identity["schema_version"]
    assert digest(identity) == episode["episode_digest"] == index["episode_digest"]
    assert judgment.keys() == {
        "schema_version",
        "episode_digest",
        "judge_digest",
        "judge_kind",
        "verdict",
        "score",
        "evidence",
        "uncertainty",
        "timestamp_utc",
        "signature",
        "public_key_hex",
    }
    assert judgment["schema_version"] == "commons.judgment/1.0"
    assert judgment["episode_digest"] == episode["episode_digest"]
    assert judgment["judge_kind"] == "code"
    assert judgment["evidence"]["source"] == "official_benchmark"
    assert (
        judgment["evidence"]["result_sha256"] == index["artifacts"]["result"]["sha256"]
    )
    unsigned = judgment.copy()
    assert unsigned.pop("signature") is None
    assert unsigned.pop("public_key_hex") is None
    assert digest(unsigned) == index["judgment_digest"]
    assert protocol.Episode.from_dict(episode).to_dict() == episode
    assert protocol.Judgment.from_dict(judgment).to_dict() == judgment


def evidence(out, artifact):
    data = (out / artifact["path"]).read_bytes()
    assert artifact["sha256"] == hashlib.sha256(data).hexdigest()
    return data


def snapshot(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_numeric_sort_evidence_and_stable_ids(tmp_path):
    root = tmp_path / "input"
    files = osworld(steps=range(1, 14))
    write_trial(root, files)
    archive = make_zip(root, tmp_path / "runs.zip")
    folder_out = tmp_path / "folder"
    zip_out = tmp_path / "zip"
    zip_out.mkdir()
    assert ingest.ingest(folder_out, local_dir=root) == 1
    assert ingest.ingest(zip_out, zip_url=str(archive)) == 1
    assert snapshot(zip_out) == snapshot(folder_out)
    (episode,) = rows(zip_out, "episodes")
    (judgment,) = rows(zip_out, "judgments")
    (index,) = rows(zip_out, "index")
    assert_protocol(episode, judgment, index)
    assert index["domain"] == "libreoffice_writer"
    assert index["task_id"] == "writer-01"
    assert index["model"] == "model"
    assert index["step_count"] == 13
    assert index["license"] == "MIT"
    assert index["dataset"] == "xlangai/ubuntu_osworld_verified_trajs"
    assert episode["instruction"] == "Copy the café menu"
    assert episode["trajectory"] == [
        json.loads(line) for line in files["traj.jsonl"].splitlines()
    ]
    assert judgment["score"] == 1 and judgment["verdict"] == "right"
    assert judgment["timestamp_utc"] == "1970-01-01T00:00:00Z"
    assert judgment["evidence"]["timestamp_source"] == "unavailable"
    artifacts = index["artifacts"]
    for label in ("start", "end"):
        image = episode[label + "_state"]["screenshot"]
        assert image["sha256"] == artifacts[label]["sha256"]
        assert image["path"] == f"blobs/{image['sha256']}.png"
        assert image.keys() == {"media_type", "sha256", "path"}
        assert evidence(zip_out, image) == evidence(zip_out, artifacts[label])
    assert evidence(zip_out, artifacts["start"]) == b"frame 1"
    assert evidence(zip_out, artifacts["end"]) == b"frame 13"
    assert evidence(zip_out, artifacts["trajectory"]) == files["traj.jsonl"]
    assert evidence(zip_out, artifacts["result"]) == files["result.txt"]
    # One copy of each image, outside the JSONL.
    blobs = {episode[s]["screenshot"]["path"] for s in ("start_state", "end_state")}
    assert {str(p.relative_to(zip_out)) for p in zip_out.rglob("*.png")} == blobs


def test_changing_verdict_preserves_episode_changing_evidence_does_not(tmp_path):
    root = tmp_path / "input"
    trial = write_trial(root, osworld())

    def ids(name):
        out = tmp_path / name
        ingest.ingest(out, local_dir=root)
        (record,) = rows(out, "index")
        return record["episode_digest"], record["judgment_digest"]

    before = ids("original")
    (trial / "result.txt").write_bytes(b"0")
    corrected = ids("corrected")
    assert before[0] == corrected[0]
    assert before[1] != corrected[1]
    next(trial.glob("step_13_*")).write_bytes(b"different")
    changed = ids("changed")
    assert changed[0] != corrected[0]
    assert changed[1] != corrected[1]


def test_cli_filters_before_limit(tmp_path, capsys):
    root, out = tmp_path / "input", tmp_path / "out"
    write_trial(root, osworld(), "chrome/z")
    write_trial(root, osworld(), "chrome/b")
    write_trial(root, osworld(b"0"), "chrome/a")
    write_trial(root, osworld(), "calc/skip")
    assert (
        ingest.main(
            [
                "--local-dir",
                str(root),
                "--domains",
                "gimp,chrome",
                "vlc",
                "--only-pass",
                "--limit",
                "1",
                "--out-dir",
                str(out),
            ]
        )
        == 0
    )
    assert "1 episode" in capsys.readouterr().out
    assert rows(out, "index")[0]["task_id"] in {"b", "z"}
    assert len(rows(out, "judgments")) == 1


def test_single_task_one_frame_and_partial_credit(tmp_path):
    trial = write_trial(tmp_path, osworld(b"0.5", steps=(10,)))
    out = tmp_path / "out"
    ingest.ingest(out, local_dir=trial)
    (record,) = rows(out, "index")
    assert record["task_id"] == "writer-01"
    assert record["domain"] == "libreoffice_writer"
    assert evidence(out, record["artifacts"]["start"]) == b"frame 10"
    assert evidence(out, record["artifacts"]["end"]) == b"frame 10"
    (judgment,) = rows(out, "judgments")
    assert judgment["verdict"] == "wrong"
    assert judgment["score"] == 0.5


@pytest.mark.parametrize(
    "kwargs", [{"limit": 0}, {"domains": ["vlc"]}, {"only_pass": True}]
)
def test_no_matches_writes_empty_manifests(tmp_path, kwargs):
    root, out = tmp_path / "input", tmp_path / "out"
    write_trial(root, osworld(b"0.0"))
    assert ingest.ingest(out, local_dir=root, **kwargs) == 0
    assert rows(out, "episodes") == rows(out, "judgments") == []


def atif(*steps):
    return json.dumps(
        {
            "schema_version": "ATIF-v1.6",
            "session_id": "run-1",
            "agent": {"name": "agent", "version": "0.2", "model_name": "agent-model"},
            "steps": steps
            or [{"step_id": 1, "source": "user", "message": "Fix the build"}],
        }
    ).encode()


def test_harbor_multimodal_message_and_observation(tmp_path):
    def image(path):
        return {"type": "image", "source": {"path": path, "media_type": "image/png"}}

    trace = atif(
        {
            "step_id": 1,
            "source": "user",
            "message": [
                {"type": "text", "text": "Open settings"},
                image("images/z.png"),
            ],
        },
        {
            "step_id": 2,
            "source": "agent",
            "message": "done",
            "observation": {
                "results": [{"content": [image("images/a.png")]}],
            },
        },
    )
    root, out = tmp_path / "input", tmp_path / "out"
    write_trial(
        root,
        {
            "agent/trajectory.json": trace,
            "agent/images/z.png": b"first",
            "agent/images/a.png": b"last",
            "verifier/reward.txt": b"1.0",
            "verifier/reward.json": b'{"reward":0}',
            "result.json": b'{"task_name":"settings","finished_at":"2026-02-04T19:15:07-05:00"}',
        },
        "desktop/trial-01",
    )
    ingest.ingest(out, zip_url=str(make_zip(root, tmp_path / "harbor.zip")))
    (episode,) = rows(out, "episodes")
    (record,) = rows(out, "index")
    assert record["benchmark"] == "Harbor"
    assert "license" not in record
    assert record["task_id"] == "settings"
    assert episode["trajectory"] == json.loads(trace)["steps"]
    assert episode["instruction"] == "Open settings"
    assert record["model"] == "agent-model"
    assert evidence(out, record["artifacts"]["trajectory"]) == trace
    assert evidence(out, record["artifacts"]["start"]) == b"first"
    assert evidence(out, record["artifacts"]["end"]) == b"last"
    (judgment,) = rows(out, "judgments")
    assert_protocol(episode, judgment, record)
    assert judgment["verdict"] == "wrong"
    assert judgment["timestamp_utc"] == "2026-02-05T00:15:07Z"
    assert evidence(out, record["artifacts"]["result"]) == b'{"reward":0}'


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("verifier/reward.txt", b"1.0"),
        ("verifier/reward.json", b'{"accuracy":1}'),
        ("result.json", b'{"verifier_result":{"rewards":{"reward":1}}}'),
    ],
)
def test_harbor_text_only(tmp_path, name, value):
    root, out = tmp_path / "input", tmp_path / "out"
    write_trial(root, {"agent/trajectory.json": atif(), name: value}, "terminal/trial")
    assert ingest.ingest(out, local_dir=root, only_pass=True) == 1
    (record,) = rows(out, "index")
    assert record["domain"] == "terminal"
    assert set(record["artifacts"]) == {"trajectory", "result"}
    (judgment,) = rows(out, "judgments")
    assert judgment["verdict"] == "right"
    assert evidence(out, record["artifacts"]["result"]) == value


def test_atif_no_verifier_does_not_invent_a_score(tmp_path):
    root, out = tmp_path / "input", tmp_path / "out"
    trace = atif(
        {"source": "agent", "step_id": 1, "message": "passed", "metrics": {"reward": 1}}
    )
    write_trial(
        root,
        {"atif.json": trace, "images/step_2.png": b"a", "images/step_10.png": b"b"},
        "task",
    )
    assert ingest.ingest(out, local_dir=root) == 1
    (record,) = rows(out, "index")
    assert record["judgment_digest"] is None
    assert evidence(out, record["artifacts"]["end"]) == b"b"
    assert rows(out, "judgments") == []
    assert ingest.ingest(tmp_path / "passes", local_dir=root, only_pass=True) == 0


class FakeHTTP:
    """Serve ranges from bytes. No sockets or background server."""

    def __init__(self, data):
        self.data = data
        self.requests = []
        self.etag = '"original"'

    def __call__(self, request, timeout):
        assert request.full_url == URL
        assert request.get_method() == "GET"
        assert timeout > 0
        assert request.get_header("Accept-encoding") == "identity"
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", request.get_header("Range"))
        start, end = map(int, match.groups())
        assert 0 <= start <= end < len(self.data)
        self.requests.append((start, end, request.get_header("If-range")))
        response = io.BytesIO(self.data[start : end + 1])
        response.status = 206
        response.headers = {
            "Content-Range": f"bytes {start}-{end}/{len(self.data)}",
            "ETag": self.etag,
        }
        return response


def test_http_zip_reads_only_selected_ranges(tmp_path, monkeypatch):
    path = tmp_path / "large.zip"
    with zipfile.ZipFile(path, "w") as z:
        for name, content in osworld().items():
            z.writestr(f"{WRITER}/{name}", content)
        z.writestr(f"{WRITER}/step_11.png", b"x" * 2_000_000)
    fake = FakeHTTP(path.read_bytes())
    monkeypatch.setattr(ingest, "urlopen", fake)
    out = tmp_path / "out"
    assert ingest.main(["--zip-url", URL, "--out-dir", str(out)]) == 0
    (record,) = rows(out, "index")
    assert evidence(out, record["artifacts"]["end"]) == b"frame 13"
    assert fake.requests[0] == (0, 0, None)
    assert all(tag == fake.etag for _, _, tag in fake.requests[1:])
    assert sum(end - start + 1 for start, end, _ in fake.requests) < 200_000
    assert not any(start <= 1_000_000 <= end for start, end, _ in fake.requests)


def test_range_file_seek_read_cache_eof_and_close(monkeypatch):
    fake = FakeHTTP(bytes(range(256)) * 400)
    monkeypatch.setattr(ingest, "urlopen", fake)
    with ingest.RangeFile(URL) as stream:
        assert stream.seekable() and stream.readable()
        assert stream.tell() == 0
        assert stream.read(0) == b""
        assert stream.read(3) == b"\x00\x01\x02"
        calls = len(fake.requests)
        assert stream.seek(-1, io.SEEK_CUR) == 2
        buf = bytearray(4)
        assert stream.readinto(buf) == 4
        assert buf == bytes(range(2, 6))
        assert len(fake.requests) == calls
        assert stream.seek(-2, io.SEEK_END) == len(fake.data) - 2
        assert stream.read() == b"\xfe\xff"
        assert stream.read(8) == b""
        stream.seek(10, io.SEEK_END)
        assert stream.read() == b""
        with pytest.raises(OSError):
            stream.seek(-1)
        with pytest.raises(ValueError):
            stream.seek(0, 42)
    with pytest.raises(ValueError):
        stream.read(1)


@pytest.mark.parametrize(
    "problem", ["ignored", "offset", "short", "encoded", "changed", "size"]
)
def test_range_file_rejects_unreliable_responses(problem, monkeypatch):
    fake = FakeHTTP(b"abcdef")

    def broken(request, timeout):
        response = fake(request, timeout)
        if len(fake.requests) > 1:
            if problem == "ignored":
                response.status = 200
                response.read = lambda *args: pytest.fail("read a full response")
            elif problem == "offset":
                response.headers["Content-Range"] = "bytes 0-4/6"
            elif problem == "short":
                response.truncate(2)
            elif problem == "encoded":
                response.headers["Content-Encoding"] = "gzip"
            elif problem == "changed":
                response.headers["ETag"] = '"new"'
            elif problem == "size":
                response.headers["Content-Range"] = "bytes 1-5/7"
        return response

    monkeypatch.setattr(ingest, "urlopen", broken)
    with ingest.RangeFile(URL, retries=0) as stream:
        with pytest.raises(OSError):
            stream.read(3)


def test_transient_http_failure_retries_same_range(monkeypatch):
    fake = FakeHTTP(b"abc")
    attempts = []

    def flaky(request, timeout):
        attempts.append(request.get_header("Range"))
        if len(attempts) == 1:
            raise HTTPError(URL, 503, "unavailable", {}, io.BytesIO())
        return fake(request, timeout)

    monkeypatch.setattr(ingest, "urlopen", flaky)
    monkeypatch.setattr(ingest.time, "sleep", lambda delay: None)
    with ingest.RangeFile(URL) as stream:
        assert stream.read() == b"abc"
    assert attempts == ["bytes=0-0", "bytes=0-0", "bytes=1-2"]


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("result.txt", b"NaN"),
        ("result.txt", b"inf"),
        ("result.txt", b"1.5"),
        ("result.txt", None),
        ("traj.jsonl", b"not json\n"),
        ("traj.jsonl", b"[]"),
        ("step_1_20250725@010032.png", b""),
    ],
)
def test_invalid_input_does_not_publish_partial_results(tmp_path, name, data):
    root, out = tmp_path / "input", tmp_path / "out"
    write_trial(root, osworld(), "gimp/a")
    files = osworld()
    if data is None:
        del files[name]
    else:
        files[name] = data
    write_trial(root, files, "gimp/b")
    with pytest.raises(ValueError, match=re.escape(name)):
        ingest.ingest(out, local_dir=root)
    assert not out.exists()


def test_existing_export_is_preserved(tmp_path):
    root, out = tmp_path / "input", tmp_path / "out"
    write_trial(root, osworld())
    ingest.ingest(out, local_dir=root)
    before = snapshot(out)
    with pytest.raises(FileExistsError):
        ingest.ingest(out, local_dir=root)
    assert snapshot(out) == before


@pytest.mark.parametrize(
    "path", ["../escape", "/absolute", "c:\\escape", "bad/../../escape"]
)
def test_unsafe_zip_names(tmp_path, path):
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr(path, b"bad")
    with pytest.raises(ValueError, match="unsafe input path"):
        ingest.ingest(tmp_path / "out", zip_url=str(archive))


@pytest.mark.parametrize(
    "path", ["../outside.png", "https://example.invalid/untrusted.png"]
)
def test_atif_references_cannot_escape(tmp_path, path):
    trace = atif({"message": [{"type": "image", "source": {"path": path}}]})
    root = tmp_path / "input"
    write_trial(root, {"trajectory.json": trace}, "trial")
    with pytest.raises(ValueError, match="unsafe input path"):
        ingest.ingest(tmp_path / "out", local_dir=root)


def test_cli_requires_one_source_and_valid_limit(tmp_path):
    for args in (
        [],
        ["--zip-url", URL, "--local-dir", "."],
        ["--local-dir", ".", "--limit", "-1"],
    ):
        with pytest.raises(SystemExit) as exc:
            ingest.main(["--out-dir", str(tmp_path / "out"), *args])
        assert exc.value.code == 2


@pytest.mark.parametrize(
    ("n", "expected"), [(1, 0.01), (8, 0.07725530557208), (64, 0.474403512474438)]
)
def test_best_of_n(n, expected):
    assert ingest.best_of_n_false_pass_rate(0.01, n) == pytest.approx(
        expected, abs=1e-14
    )
    assert ingest.best_of_n_false_pass_rate(0, n) == 0
    assert ingest.best_of_n_false_pass_rate(1, n) == 1
    assert ingest.best_of_n_false_pass_rate(1e-20, n) == pytest.approx(
        n * 1e-20, rel=1e-12
    )


def test_reward_precision():
    assert ingest.rl_reward_precision(0.01, 0.01) == pytest.approx(0.50251256281407)
    assert ingest.rl_reward_precision(1, 1) == 1
    assert ingest.rl_reward_precision(0.2, 0) == 1
    assert ingest.rl_reward_precision(0, 1) == 0
    with pytest.raises(ValueError):
        ingest.rl_reward_precision(0, 0)


@pytest.mark.parametrize(
    ("k", "n", "expected"),
    [
        (0, 300, 0.01222097469429355),
        (1, 20, 0.248732762772028),
        (5, 10, 0.812913971552601),
        (19, 20, 0.975 ** (1 / 20)),
        (300, 300, 1),
    ],
)
def test_clopper_pearson(k, n, expected):
    assert ingest.clopper_pearson_upper(k, n) == pytest.approx(expected, abs=1e-13)


def test_clopper_pearson_nondefault_alpha_and_large_sample():
    assert ingest.clopper_pearson_upper(0, 20, alpha=0.1) == pytest.approx(
        1 - 0.05**0.05
    )
    assert ingest.clopper_pearson_upper(5000, 10000) == pytest.approx(
        0.50984862, abs=1e-7
    )


@pytest.mark.parametrize(
    ("func", "args"),
    [
        (ingest.best_of_n_false_pass_rate, (0.01, 0)),
        (ingest.best_of_n_false_pass_rate, (0.01, 1.5)),
        (ingest.best_of_n_false_pass_rate, (-0.1, 8)),
        (ingest.rl_reward_precision, (float("nan"), 0.5)),
        (ingest.rl_reward_precision, (0.1, 1.01)),
        (ingest.clopper_pearson_upper, (0, 0)),
        (ingest.clopper_pearson_upper, (-1, 300)),
        (ingest.clopper_pearson_upper, (5, 4)),
        (ingest.clopper_pearson_upper, (1, 20, 0)),
        (ingest.clopper_pearson_upper, (1, 20, 1)),
    ],
)
def test_bad_math_inputs(func, args):
    with pytest.raises(ValueError):
        func(*args)


def test_single_domain_directory(tmp_path):
    domain = tmp_path / "gimp"
    write_trial(domain, osworld(), "task-a")
    write_trial(domain, osworld(), "task-b")
    out = tmp_path / "out"
    assert ingest.ingest(out, local_dir=domain, domains="gimp") == 2
    assert [r["task_id"] for r in rows(out, "index")] == ["task-a", "task-b"]


def test_zip64_and_missing_instruction(tmp_path, monkeypatch):
    # Exercise ZIP64 headers and end-of-directory records with small fixtures.
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 128)
    root, out = tmp_path / "input", tmp_path / "out"
    files = osworld()
    files["traj.jsonl"] = b'{"action":"click"}\n'
    write_trial(root, files)
    archive = make_zip(root, tmp_path / "runs.zip")
    assert b"PK\x06\x06" in archive.read_bytes()
    monkeypatch.setattr(ingest, "urlopen", FakeHTTP(archive.read_bytes()))
    assert ingest.ingest(out, zip_url=URL) == 1
    (episode,) = rows(out, "episodes")
    assert episode["instruction"].startswith("[Instruction unavailable")
    assert episode["trajectory"] == [{"action": "click"}]
    assert_protocol(episode, rows(out, "judgments")[0], rows(out, "index")[0])


def test_range_file_large_offsets_do_not_wrap(monkeypatch):
    size = 2**33 + 19

    def serve(request, timeout):
        interval = request.get_header("Range").removeprefix("bytes=")
        assert interval in {"0-0", f"{size - 4}-{size - 1}"}
        response = io.BytesIO(b"A" if interval == "0-0" else b"tail")
        response.status = 206
        response.headers = {"Content-Range": f"bytes {interval}/{size}"}
        return response

    monkeypatch.setattr(ingest, "urlopen", serve)
    with ingest.RangeFile(URL) as stream:
        assert stream.seek(-4, io.SEEK_END) == size - 4
        assert stream.read(32) == b"tail"


def test_missing_screenshots_cannot_publish_an_osworld_pair(tmp_path):
    files = {"result.txt": b"1", "traj.jsonl": b'{"step":1}'}
    root = tmp_path / "input"
    write_trial(root, files)
    with pytest.raises(ValueError, match="no step screenshots"):
        ingest.ingest(tmp_path / "out", local_dir=root)


def test_symlink_to_outside_trial_is_not_read(tmp_path):
    root = tmp_path / "input"
    trial = write_trial(root, {"trajectory.json": atif()}, "trial")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"outside")
    (trial / "step_1.png").symlink_to(outside)
    out = tmp_path / "out"
    ingest.ingest(out, local_dir=root)
    assert rows(out, "episodes")[0]["start_state"]["screenshot"] is None


@pytest.mark.parametrize(
    "reward", [b"NaN", b"true", b'{"a":1,"b":0}', b'{"reward":"1"}']
)
def test_unusable_rewards_do_not_become_verdicts(tmp_path, reward):
    root, out = tmp_path / "input", tmp_path / "out"
    write_trial(
        root, {"agent/trajectory.json": atif(), "verifier/reward.json": reward}, "task"
    )
    with pytest.raises(ValueError, match="reward.json"):
        ingest.ingest(out, local_dir=root)
    assert not out.exists()


def many_domains(root):
    for domain, size in (("calc", 40), ("chrome", 5), ("gimp", 5), ("vlc", 1)):
        for n in range(size):
            write_trial(root, osworld(b"1" if n % 2 else b"0"), f"{domain}/t{n:02}")
    return root


def sampled(root, out, **kwargs):
    ingest.ingest(out, local_dir=root, **kwargs)
    return [(r["domain"], r["task_id"]) for r in rows(out, "index")]


def test_limit_draws_a_seeded_sample_from_every_domain(tmp_path):
    root = many_domains(tmp_path / "input")
    one = sampled(root, tmp_path / "one", limit=10, random_seed=1)
    counts = {d: sum(x == d for x, _ in one) for d, _ in one}
    assert counts == {"calc": 3, "chrome": 3, "gimp": 3, "vlc": 1}
    assert one == sampled(root, tmp_path / "again", limit=10, random_seed=1)
    assert one[:4] == sampled(root, tmp_path / "less", limit=4, random_seed=1)
    archive = make_zip(root, tmp_path / "runs.zip")
    ingest.ingest(tmp_path / "zip", zip_url=str(archive), limit=10, random_seed=1)
    assert snapshot(tmp_path / "zip") == snapshot(tmp_path / "one")

    others = [
        sampled(root, tmp_path / f"seed{n}", limit=1, random_seed=n) for n in range(12)
    ]
    # A single draw must not always come from the first domain or the first task.
    assert len({domain for ((domain, _),) in others}) > 1
    assert len({task for ((_, task),) in others}) > 1


def test_sample_fills_each_domain_with_matching_trials_only(tmp_path):
    root = many_domains(tmp_path / "input")
    passed = sampled(root, tmp_path / "out", limit=6, only_pass=True, random_seed=3)
    # chrome and gimp have two passing trials each, and vlc has none.
    assert sorted(domain for domain, _ in passed) == ["calc", "calc"] + [
        "chrome",
        "chrome",
        "gimp",
        "gimp",
    ]
    assert all(int(task[1:]) % 2 for _, task in passed)


def test_cli_random_seed(tmp_path):
    root = many_domains(tmp_path / "input")
    args = ["--local-dir", str(root), "--limit", "5", "--random-seed", "9"]
    assert ingest.main([*args, "--out-dir", str(tmp_path / "cli")]) == 0
    ingest.ingest(tmp_path / "api", local_dir=root, limit=5, random_seed=9)
    assert snapshot(tmp_path / "cli") == snapshot(tmp_path / "api")


def test_harbor_sample_uses_the_job_folder_as_its_domain():
    path = ingest.PurePosixPath
    assert ingest._path_domain(path("web/t1/agent/trajectory.json")) == "web"
    assert ingest._path_domain(path("web/t1/trajectory.json")) == "web"
    assert ingest._path_domain(path("run/model/gimp/t1/traj.jsonl")) == "gimp"


def test_same_screenshot_is_stored_once_and_jsonl_stays_small(tmp_path):
    root, out = tmp_path / "input", tmp_path / "out"
    files = {k: v for k, v in osworld().items() if not k.startswith("step_")}
    files["step_1.JPG"] = b"\xff" * 500_000
    write_trial(root, files, "gimp/a")
    write_trial(root, files, "gimp/b")
    ingest.ingest(out, local_dir=root)
    (blob,) = (out / "blobs").iterdir()
    assert blob.name == hashlib.sha256(files["step_1.JPG"]).hexdigest() + ".jpg"
    assert (out / "episodes.jsonl").stat().st_size < 10_000
    shot = rows(out, "episodes")[0]["end_state"]["screenshot"]
    assert shot["media_type"] == "image/jpeg"


def test_harbor_runs_without_screenshots_do_not_share_a_cached_verdict(tmp_path):
    root, out = tmp_path / "input", tmp_path / "out"
    for name, message in (("a", "made it"), ("b", "gave up")):
        step = {"step_id": 2, "source": "agent", "message": message}
        user = {"step_id": 1, "source": "user", "message": "Fix the build"}
        trace = {"agent/trajectory.json": atif(user, step)}
        reward = b"1" if name == "a" else b"0"
        result = {"verifier/reward.txt": reward, "result.json": b'{"task_name":"t"}'}
        write_trial(root, {**trace, **result}, f"jobs/{name}")
    ingest.ingest(out, local_dir=root)
    first, second = map(protocol.Episode.from_dict, rows(out, "episodes"))
    passed, failed = map(protocol.Judgment.from_dict, rows(out, "judgments"))
    assert first.end_state_digest == second.end_state_digest
    assert first.start_state == second.start_state
    cache = protocol.VerdictCache()
    cache.put(first, passed)
    assert cache.get(second, passed.judge_digest) is None
    cache.put(second, failed)
