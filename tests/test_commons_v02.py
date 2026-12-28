"""Tests for OpenAdapt Commons v0.2 capabilities.

Covers:
- Repeated-seed reset determinism (catches leaks even when len(seeds) >= resets).
- Maturity tiers and trivial stub detection/blocking.
- Empty Commons PR rejection vs. unrelated non-Commons PR pass.
- App tested LibreOffice Calc .ods runner (`scripts/commons_run.py`).
- Canonical Ed25519 receipt signing and verification (`--emit-receipt`, `--verify-receipts`).
- Red-Team verifier-break track (`false_pass` and `false_fail`).
- No-code raw fixture drop compiler (`scripts/commons_compile_raw.py`).
- Stock open-weights VLM frontier-gap scorer (`scripts/commons_frontier_score.py`).
- Non-blocking required-check workflow contract (`.github/workflows/commons-pr-gate.yml`).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import commons_ci_gate as gate  # noqa: E402
import commons_compile_raw as compiler  # noqa: E402
import commons_frontier_score as scorer  # noqa: E402
import commons_run as runner  # noqa: E402

CALC_APP_FIXTURE = REPO_ROOT / "commons" / "fixtures" / "track1a_calc_app_tested"
CALC_CSV_FIXTURE = REPO_ROOT / "commons" / "fixtures" / "track1a_sample_calc_budget"
REDTEAM_FIXTURE = REPO_ROOT / "commons" / "fixtures" / "redteam_sample_calc_break"
RECEIPTS_DIR = REPO_ROOT / "commons" / "receipts"


# ---------------------------------------------------------------------------
# 1. Repeated-seed reset determinism
# ---------------------------------------------------------------------------


def test_reset_determinism_catches_non_deterministic_same_seed_even_with_10_distinct_seeds(
    tmp_path: Path,
) -> None:
    task_dir = tmp_path / "leaky_task"
    task_dir.mkdir()
    (task_dir / "env.yaml").write_text(
        yaml.safe_dump(
            {
                "format": "cu.env/1.0",
                "id": "leaky-reset-v1",
                "track": "1a",
                "app": "libreoffice-calc",
                "maturity": "fixture_tested",
                "instruction": "Update counter file.",
                "target": "leaky_target",
                "verifier": "exact_value",
                "seeds": list(range(10)),
                "max_steps": 1,
                "goal": {"value": 999},
            }
        ),
        encoding="utf-8",
    )
    (task_dir / "fixture.py").write_text(
        """
from pathlib import Path
from tempfile import TemporaryDirectory
import json

class LeakyTarget:
    counter = 0
    sandbox = None
    def close(self):
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None
    def reset(self, seed):
        self.close()
        self.sandbox = TemporaryDirectory()
        self.path = Path(self.sandbox.name) / "state.json"
        self.counter += 1
        self.path.write_text(json.dumps({"seed": seed, "drift": self.counter}), encoding="utf-8")
        return {"seed": seed}, {}
    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))
    def act(self, action):
        self.path.write_text(json.dumps(action), encoding="utf-8")
        return self.read(), True, {}

TARGETS = {"leaky_target": LeakyTarget}
WRONG_ACTION = {"value": 1}
def policy(obs, info):
    return {"value": 999}
""",
        encoding="utf-8",
    )
    (task_dir / "verify.py").write_text(
        """
def exact_value(before, after, goal):
    if after == goal:
        return "verified", 1.0
    if after == before:
        return "halted_before_effect", 0.0
    return "wrong_effect", 0.0
VERIFIERS = {"exact_value": exact_value}
""",
        encoding="utf-8",
    )
    with pytest.raises(gate.GateError, match="Non-deterministic reset for seed=0"):
        gate.validate_track_1a(task_dir, resets=10)


# ---------------------------------------------------------------------------
# 2. Maturity tiers & trivial stub detection / blocking
# ---------------------------------------------------------------------------


def _write_trivial_stub_task(task_dir: Path, *, maturity: str) -> None:
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "env.yaml").write_text(
        yaml.safe_dump(
            {
                "format": "cu.env/1.0",
                "id": "trivial-stub-v1",
                "track": "1a",
                "app": "libreoffice-calc",
                "maturity": maturity,
                "instruction": "Set string to done.",
                "target": "stub_target",
                "verifier": "check_done",
                "seeds": [0, 1],
                "max_steps": 1,
                "goal": "done",
            }
        ),
        encoding="utf-8",
    )
    (task_dir / "fixture.py").write_text(
        """
class StubTarget:
    state = ""
    def close(self):
        pass
    def reset(self, seed):
        self.state = f"init-{seed}"
        return self.state, {}
    def read(self):
        return self.state
    def act(self, action):
        self.state = action
        return self.state, True, {}

TARGETS = {"stub_target": StubTarget}
WRONG_ACTION = "wrong"
def policy(obs, info):
    return "done"
""",
        encoding="utf-8",
    )
    (task_dir / "verify.py").write_text(
        """
def check_done(before, after, goal):
    if after == goal:
        return "verified", 1.0
    return "wrong_effect", 0.0
VERIFIERS = {"check_done": check_done}
""",
        encoding="utf-8",
    )


def test_trivial_stub_flagged_in_fixture_tested_and_blocked_in_app_tested(
    tmp_path: Path,
) -> None:
    stub_fix = tmp_path / "stub_fixture_tested"
    _write_trivial_stub_task(stub_fix, maturity="fixture_tested")
    res = gate.validate_track_1a(stub_fix, resets=2)
    assert res["passed"] is True
    assert res["maturity_tier"] == "Fixture tested"
    assert any("trivial_stub_detected" in w for w in res["warnings"])

    stub_app = tmp_path / "stub_app_tested"
    _write_trivial_stub_task(stub_app, maturity="app_tested")
    with pytest.raises(gate.GateError, match="Trivial stub blocked"):
        gate.validate_track_1a(stub_app, resets=2)


def test_csv_fixture_blocked_from_claiming_app_tested(tmp_path: Path) -> None:
    copy_dir = tmp_path / "fake_app_tested_csv"
    shutil.copytree(CALC_CSV_FIXTURE, copy_dir)
    env_path = copy_dir / "env.yaml"
    spec = yaml.safe_load(env_path.read_text(encoding="utf-8"))
    spec["maturity"] = "app_tested"
    env_path.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    with pytest.raises(gate.GateError, match="without real app or second-process"):
        gate.validate_track_1a(copy_dir, resets=2)


# ---------------------------------------------------------------------------
# 3. Changed-PR empty-Commons-PR failure vs. unrelated PR pass
# ---------------------------------------------------------------------------


def _init_temp_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=root, check=True)
    (root / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=root, check=True)


def test_changed_from_passes_unrelated_pr_and_fails_empty_commons_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_temp_git_repo(repo)

    # Commit 1: unrelated file change (non-Commons PR).
    (repo / "README.md").write_text("base\nunrelated edit\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "unrelated"], cwd=repo, check=True)

    monkeypatch.setattr(gate, "REPO_ROOT", repo)
    out1 = tmp_path / "unrelated.json"
    rc1 = gate.main(["--changed-from", "HEAD^1", "--json-out", str(out1)])
    assert rc1 == 0
    summary1 = json.loads(out1.read_text(encoding="utf-8"))
    assert summary1["status"] == "no commons changes"

    # Declaring a Commons PR with zero valid submissions must fail.
    out_decl = tmp_path / "declared_empty.json"
    rc_decl = gate.main(
        ["--changed-from", "HEAD^1", "--declare-commons-pr", "--json-out", str(out_decl)]
    )
    assert rc_decl == 1
    assert json.loads(out_decl.read_text(encoding="utf-8"))["status"] == "empty_commons_pr"

    # Commit 2: touches commons/ with zero valid submissions -> must FAIL.
    broken = repo / "commons" / "submissions" / "incomplete-task"
    broken.mkdir(parents=True)
    (broken / "README.md").write_text("no env.yaml here\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "empty commons"], cwd=repo, check=True)

    out2 = tmp_path / "empty_commons.json"
    rc2 = gate.main(["--changed-from", "HEAD^1", "--json-out", str(out2)])
    assert rc2 == 1
    assert json.loads(out2.read_text(encoding="utf-8"))["status"] == "empty_commons_pr"


RAW_PACK = {
    "spec.md": "app: libreoffice-calc\ninstruction: Set Hosting to 420.\n",
    "s_0.csv": "item,amount\nHosting,300\n",
    "expected_output.csv": "item,amount\nHosting,420\n",
    "wrong_output.csv": "item,amount\nHosting,402\n",
}


@pytest.mark.parametrize(
    ("changes", "expected_error"),
    [
        ({}, None),
        ({"spec.md": None, "SPEC.md": RAW_PACK["spec.md"]}, None),
        ({n: f"\xff me@corp.test {n}" for n in RAW_PACK if n != "spec.md"}, None),
        ({"wrong_output.csv": None}, "Missing wrong_output"),
        ({"spec.md": None}, "Missing spec.md"),
        ({"wrong_output.csv": RAW_PACK["s_0.csv"]}, "must all differ"),
        ({"s_0.csv": "item,amount\nme@corp.test,300\n"}, "non_synthetic_email"),
        ({"setup.exe": "x"}, "Proprietary binary"),
        ({"../../run.py": "x"}, "zero valid submissions"),
    ],
)
def test_changed_from_checks_a_raw_pack_without_a_submission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, str | None],
    expected_error: str | None,
) -> None:
    # Issue #3011 asks people for a pull request with only a commons/raw/ folder.
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_temp_git_repo(repo)
    pack = repo / "commons" / "raw" / "calc-hosting"
    pack.mkdir(parents=True)
    for name, text in {**RAW_PACK, **changes}.items():
        if text is not None:
            # "\xff" stands for a binary file, which is not valid UTF-8.
            encoding = "latin-1" if text.startswith("\xff") else "utf-8"
            (pack / name).write_text(text, encoding=encoding)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "raw pack"], cwd=repo, check=True)

    monkeypatch.setattr(gate, "REPO_ROOT", repo)
    out = tmp_path / "report.json"
    rc = gate.main(["--changed-from", "HEAD^1", "--json-out", str(out)])
    report = json.loads(out.read_text(encoding="utf-8"))
    assert rc == (1 if expected_error else 0)
    assert report["passed"] is (expected_error is None)
    if expected_error:
        assert expected_error in json.dumps(report)
    else:
        assert report["status"] == "raw packs only"


# ---------------------------------------------------------------------------
# 4. App tested LibreOffice Calc runner + .ods fixture
# ---------------------------------------------------------------------------


def test_app_tested_calc_fixture_and_runner_emit_signed_receipt(tmp_path: Path) -> None:
    res = runner.run_task(CALC_APP_FIXTURE, resets=10, backend="ods-native")
    assert res["passed"] is True
    assert res["maturity_tier"] == "App tested"
    assert res["resets_passed"] == 10
    assert res["wrong_state_rejected"] is True
    assert res["reopen_verified_second_process"] is True

    receipt_dir = tmp_path / "receipts"
    rc = runner.main(
        [
            str(CALC_APP_FIXTURE),
            "--resets",
            "3",
            "--backend",
            "ods-native",
            "--emit-receipt",
            str(receipt_dir),
            "--handle",
            "test-runner",
        ]
    )
    assert rc == 0
    verified = gate.verify_receipts_dir(receipt_dir)
    assert len(verified) == 1
    assert verified[0]["maturity_tier"] == "App tested"
    assert verified[0]["track"] == "1A"
    assert verified[0]["pass"] is True


# ---------------------------------------------------------------------------
# 5. Canonical Ed25519 receipts in commons/receipts/
# ---------------------------------------------------------------------------


def test_committed_receipts_verify_and_tampering_is_rejected(tmp_path: Path) -> None:
    verified = gate.verify_receipts_dir(RECEIPTS_DIR)
    expected = len([p for p in RECEIPTS_DIR.glob("*.json") if p.name != "KEYS.json"])
    assert len(verified) == expected
    assert expected >= 3
    by_outcome = {r["outcome_kind"]: r for r in verified}
    assert set(by_outcome) == {"pass", "wrong_state_rejected", "verifier_break_locked"}
    assert by_outcome["pass"]["track"] == "1A"
    assert by_outcome["pass"]["reset_count"] == 10
    assert by_outcome["wrong_state_rejected"]["pass"] is False
    assert by_outcome["wrong_state_rejected"]["wrong_state_rejected"] is True
    assert by_outcome["verifier_break_locked"]["track"] == "red-team"

    for rec in verified:
        assert not rec["commit_sha"].startswith("b4c0e3d8")
        assert not rec["timestamp_utc"].endswith("T00:00:00Z")

    # Tampering a signed field must fail verification.
    bad_dir = tmp_path / "tampered_receipts"
    shutil.copytree(RECEIPTS_DIR, bad_dir)
    target_file = bad_dir / "baseline-track1a-calc-ods-pass.json"
    doc = json.loads(target_file.read_text(encoding="utf-8"))
    doc["reset_count"] = 99
    target_file.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    with pytest.raises(gate.GateError, match="invalid Ed25519 signature"):
        gate.verify_receipts_dir(bad_dir)

    # Placeholder commit SHA or midnight timestamp must fail even with valid signature.
    priv = Ed25519PrivateKey.generate()
    pub_hex = gate.public_key_hex_from_private(priv)
    placeholder_payload = dict(verified[0])
    placeholder_payload["commit_sha"] = "b4c0e3d8" + "0" * 32
    signed_bad_sha = gate.sign_receipt(placeholder_payload, priv)
    with pytest.raises(gate.GateError, match="placeholder commit_sha"):
        gate.verify_receipt_object(signed_bad_sha, trusted_public_keys={pub_hex})

    midnight_payload = dict(verified[0])
    midnight_payload["timestamp_utc"] = "2026-12-22T00:00:00Z"
    signed_midnight = gate.sign_receipt(midnight_payload, priv)
    with pytest.raises(gate.GateError, match="midnight placeholder"):
        gate.verify_receipt_object(signed_midnight, trusted_public_keys={pub_hex})


# ---------------------------------------------------------------------------
# 6. Red-Team (Builders vs. Breakers) track
# ---------------------------------------------------------------------------


def test_redteam_sample_fixture_passes_and_invalid_attacks_fail(tmp_path: Path) -> None:
    res = gate.validate_submission(REDTEAM_FIXTURE, resets=10)
    assert res["passed"] is True
    assert res["track"] == "red-team"
    assert res["outcome_kind"] == "verifier_break_locked"
    assert res["attack_kind"] == "false_pass"
    assert res["unhardened_attack_outcome"] == "verified"
    assert res["hardened_attack_outcome"] == "wrong_effect"

    # A red-team submission whose hardened verifier still lets the attack through must fail.
    weak_rt = tmp_path / "weak_redteam"
    shutil.copytree(REDTEAM_FIXTURE, weak_rt)
    (weak_rt / "hardened_verify.py").write_text(
        (weak_rt / "attack.py").read_text(encoding="utf-8")
        + "\nVERIFIERS = {'exact_budget_reconcile': UNHARDENED_VERIFIER}\n",
        encoding="utf-8",
    )
    with pytest.raises(gate.GateError, match="failed to reject"):
        gate.validate_red_team(weak_rt, resets=2)

    # Test a false_fail red-team submission where a valid alternative is wrongly rejected.
    ff_dir = tmp_path / "false_fail_rt"
    shutil.copytree(REDTEAM_FIXTURE, ff_dir)
    spec = yaml.safe_load((ff_dir / "redteam.yaml").read_text(encoding="utf-8"))
    spec["id"] = "redteam-false-fail-v1"
    spec["attack_kind"] = "false_fail"
    (ff_dir / "redteam.yaml").write_text(yaml.safe_dump(spec), encoding="utf-8")
    (ff_dir / "attack.py").write_text(
        """
import copy

def UNHARDENED_VERIFIER(before, after, goal):
    # Buggy verifier wrongly rejects when target_category matches case-insensitively.
    return "wrong_effect", 0.0

def build_attack_state(before, goal):
    valid = copy.deepcopy(before)
    valid[goal["target_item"]]["category"] = goal["target_category"]
    valid[goal["target_item"]]["amount_cents"] = goal["target_amount_cents"]
    valid["Total"]["amount_cents"] = sum(
        int(v["amount_cents"]) for k, v in valid.items() if k != "Total"
    )
    return valid
""",
        encoding="utf-8",
    )
    ff_res = gate.validate_red_team(ff_dir, resets=2)
    assert ff_res["passed"] is True
    assert ff_res["attack_kind"] == "false_fail"


# ---------------------------------------------------------------------------
# 7. No-code raw fixture drop compiler (`scripts/commons_compile_raw.py`)
# ---------------------------------------------------------------------------


def test_compile_raw_csv_and_json_drops_with_three_wrong_controls_and_coauthor(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_temp_git_repo(repo)

    # CSV raw drop
    raw_csv = repo / "commons" / "raw" / "calc-invoice-v1"
    raw_csv.mkdir(parents=True)
    (raw_csv / "spec.md").write_text(
        "# calc-invoice-v1\napp: libreoffice-calc\n"
        "instruction: Update Hosting to 420 and Total to 620.\n",
        encoding="utf-8",
    )
    (raw_csv / "s_0.csv").write_text(
        "item,amount\nOffice,200\nHosting,300\nTotal,500\n", encoding="utf-8"
    )
    (raw_csv / "expected_output.csv").write_text(
        "item,amount\nOffice,200\nHosting,420\nTotal,620\n", encoding="utf-8"
    )
    (raw_csv / "wrong_output.csv").write_text(
        "item,amount\nOffice,200\nHosting,420\nTotal,500\n", encoding="utf-8"
    )

    out_csv = repo / "commons" / "submissions" / "calc-invoice-v1"
    summary_csv = compiler.compile_raw_drop(
        raw_csv,
        out_csv,
        contributor="Ada Lovelace <ada@example.com>",
        dry_run=True,
        commit=True,
        repo_root=repo,
    )
    assert summary_csv["gate_result"]["passed"] is True
    assert summary_csv["gate_result"]["resets_passed"] == 10
    assert summary_csv["gate_result"]["wrong_states_checked"] == 3
    assert summary_csv["commit_sha"] is not None
    log_body = subprocess.run(
        ["git", "log", "-1", "--pretty=%B"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "Co-authored-by: Ada Lovelace <ada@example.com>" in log_body

    # JSON raw drop
    raw_json = tmp_path / "raw_json" / "vscode-wrap-v1"
    raw_json.mkdir(parents=True)
    (raw_json / "spec.md").write_text(
        "app: vscode\ninstruction: Enable wordWrap and set tabSize to 4.\n",
        encoding="utf-8",
    )
    (raw_json / "s_0.json").write_text(
        json.dumps({"wordWrap": "off", "tabSize": 2}), encoding="utf-8"
    )
    (raw_json / "expected_output.json").write_text(
        json.dumps({"wordWrap": "on", "tabSize": 4}), encoding="utf-8"
    )
    (raw_json / "wrong_output.json").write_text(
        json.dumps({"wordWrap": "on", "tabSize": 2}), encoding="utf-8"
    )
    out_json = tmp_path / "out_json"
    summary_json = compiler.compile_raw_drop(raw_json, out_json, dry_run=True)
    assert summary_json["gate_result"]["passed"] is True
    assert summary_json["gate_result"]["wrong_states_checked"] == 3


# ---------------------------------------------------------------------------
# 8. Stock open-weights VLM frontier-gap scorer (`scripts/commons_frontier_score.py`)
# ---------------------------------------------------------------------------


def _start_mock_vlm_server(pass_first_n: int) -> tuple[HTTPServer, str]:
    state = {"count": 0}
    golden = {
        "item": "Cloud Storage",
        "category": "Operations",
        "amount": 450.0,
        "recompute_total": True,
        "total_formula": "of:=SUM([.C2:.C4])",
    }
    wrong = {
        "item": "Cloud Storage",
        "category": "Operations",
        "amount": 450.0,
        "recompute_total": False,
        "total_formula": None,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            state["count"] += 1
            chosen = golden if state["count"] <= pass_first_n else wrong
            resp = {
                "choices": [{"message": {"content": json.dumps(chosen)}}],
            }
            encoded = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/v1/chat/completions"


def test_frontier_gap_scorer_with_mock_vlm_server(tmp_path: Path) -> None:
    # Case 1: stock VLM passes 1/10 (<= 2/10) while human verifier passes 10/10 -> frontier_gap=True.
    srv_gap, url_gap = _start_mock_vlm_server(pass_first_n=1)
    try:
        meta_out = tmp_path / "gap.json"
        rc = scorer.main(
            [
                str(CALC_APP_FIXTURE),
                "--endpoint",
                url_gap,
                "--seeds",
                "10",
                "--metadata-out",
                str(meta_out),
            ]
        )
        assert rc == 0
        report = json.loads(meta_out.read_text(encoding="utf-8"))
        assert report["stock_model_id"] == "Qwen/Qwen2.5-VL-7B-Instruct"
        assert report["stock_vlm_passes"] == 1
        assert report["stock_vlm_pass_rate"] == 0.1
        assert report["human_verifier_passes"] == 10
        assert report["frontier_gap"] is True
    finally:
        srv_gap.shutdown()
        srv_gap.server_close()

    # Case 2: stock VLM passes 8/10 -> frontier_gap=False.
    srv_easy, url_easy = _start_mock_vlm_server(pass_first_n=8)
    try:
        report2 = scorer.score_frontier_gap(
            CALC_APP_FIXTURE, endpoint=url_easy, num_seeds=10
        )
        assert report2["stock_vlm_passes"] == 8
        assert report2["stock_vlm_pass_rate"] == 0.8
        assert report2["frontier_gap"] is False
    finally:
        srv_easy.shutdown()
        srv_easy.server_close()

    # Case 3: refuses Fixture tested task unless explicitly allowed.
    with pytest.raises(gate.GateError, match="requires an 'App tested' task"):
        scorer.score_frontier_gap(CALC_CSV_FIXTURE, endpoint="http://127.0.0.1:9", num_seeds=1)


# ---------------------------------------------------------------------------
# 9. Required-check workflow contract (no pull_request paths filter)
# ---------------------------------------------------------------------------


def test_commons_pr_gate_workflow_has_no_paths_filter_and_verifies_receipts() -> None:
    wf_path = REPO_ROOT / ".github" / "workflows" / "commons-pr-gate.yml"
    raw = wf_path.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    triggers = doc.get("on", doc.get(True))
    assert "pull_request" in triggers
    assert "paths" not in (triggers["pull_request"] or {})
    assert "No Commons files changed; passing required gate" in raw
    assert "--verify-receipts commons/receipts" in raw
    assert "--changed-from HEAD^1" in raw
