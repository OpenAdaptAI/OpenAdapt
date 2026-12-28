"""End-to-end tests for the OpenAdapt Commons contributor funnel."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import commons_ci_gate  # noqa: E402
import commons_funnel_metrics  # noqa: E402
import commons_pr_preview  # noqa: E402

TRACK1A_FIXTURE = REPO_ROOT / "commons" / "fixtures" / "track1a_sample_calc_budget"
TRACK1A_APP_FIXTURE = REPO_ROOT / "commons" / "fixtures" / "track1a_calc_app_tested"
REDTEAM_FIXTURE = REPO_ROOT / "commons" / "fixtures" / "redteam_sample_calc_break"
TRACK1A_STARTER = REPO_ROOT / "commons" / "starters" / "track1a"
TRACK1B_STARTER = REPO_ROOT / "commons" / "starters" / "track1b"
METRICS_SAMPLE = REPO_ROOT / "commons" / "fixtures" / "funnel_metrics_sample_prs.json"


def _make_signed_cu_bundle(
    bundle_dir: Path,
    *,
    task_id: str | None = "track1a-calc-budget-reconcile-v1",
) -> Path:
    """Create a valid Ed25519-signed cu/1.0 bundle directory for testing."""
    bundle_dir.mkdir(parents=True, exist_ok=True)
    payload_files = {
        "README.md": b"# Synthetic bundle\n",
        "episodes.parquet": b"PAR1-ep",
        "events.parquet": b"PAR1-ev",
        "frames.parquet": b"PAR1-fr",
        "geometry.parquet": b"PAR1-ge",
        "steps.parquet": b"PAR1-st",
    }
    inventory = []
    for name in sorted(payload_files):
        data = payload_files[name]
        (bundle_dir / name).write_bytes(data)
        inventory.append(
            {
                "path": name,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )

    priv = Ed25519PrivateKey.generate()
    pub_hex = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    unsigned: dict[str, object] = {
        "files": inventory,
        "format": "cu/1.0",
        "license": "MIT",
        "policy": "synthetic-fixture",
        "public_key": pub_hex,
    }
    if task_id is not None:
        unsigned["task_id"] = task_id
    sig_hex = priv.sign(
        commons_ci_gate.CU_MANIFEST_TAG + commons_ci_gate.canonical_json(unsigned)
    ).hex()
    manifest = dict(unsigned, signature=sig_hex)
    (bundle_dir / "manifest.json").write_bytes(commons_ci_gate.canonical_json(manifest))
    return bundle_dir


# ---------------------------------------------------------------------------
# Track 1A: Open-source app cu.env/1.0 fixture
# ---------------------------------------------------------------------------


def test_track1a_fixture_passes_10_resets_and_rejects_wrong_state() -> None:
    assert not (TRACK1A_FIXTURE / "bundle").exists()
    res = commons_ci_gate.validate_submission(TRACK1A_FIXTURE, resets=10)
    assert res["passed"] is True
    assert res["track"] == "1a"
    assert res["maturity_tier"] == "Fixture tested"
    assert res["resets_passed"] == 10
    assert res["wrong_state_rejected"] is True
    assert res["wrong_state_outcome"] == "wrong_effect"
    assert res["bundle_manifest_sha256"] is None


def test_track1a_starter_passes_10_resets() -> None:
    res = commons_ci_gate.validate_submission(TRACK1A_STARTER, resets=10)
    assert res["passed"] is True
    assert res["track"] == "1a"
    assert res["maturity_tier"] == "Fixture tested"
    assert res["resets_passed"] == 10
    assert res["wrong_state_rejected"] is True


def test_track1a_rejects_permissive_verifier_that_passes_wrong_state(
    tmp_path: Path,
) -> None:
    copy_dir = tmp_path / "calc_bad_verify"
    shutil.copytree(TRACK1A_FIXTURE, copy_dir)
    # Replace verify.py so it accepts the planted wrong state (only checks after != before).
    (copy_dir / "verify.py").write_text(
        "def exact_budget_reconcile(before, after, goal):\n"
        "    if after == before:\n"
        "        return 'halted_before_effect', 0.0\n"
        "    return 'verified', 1.0\n"
        "VERIFIERS = {'exact_budget_reconcile': exact_budget_reconcile}\n",
        encoding="utf-8",
    )
    with pytest.raises(commons_ci_gate.GateError, match="accepted planted wrong state"):
        commons_ci_gate.validate_submission(copy_dir, resets=2)


# Accepts any change at all, so only a planted wrong state can expose it.
PERMISSIVE_VERIFIER = (
    "def exact_budget_reconcile(before, after, goal):\n"
    "    if after == before:\n"
    "        return 'halted_before_effect', 0.0\n"
    "    return 'verified', 1.0\n"
    "VERIFIERS = {'exact_budget_reconcile': exact_budget_reconcile}\n"
)


@pytest.mark.parametrize(
    "deceptive_code",
    [
        # Edits a row that does not exist, so the ledger is saved unchanged.
        "WRONG_ACTION = {**WRONG_ACTION, 'item': 'No such row'}\n",
        "WRONG_ACTIONS = [{**WRONG_ACTION, 'item': name} for name in ('x', 'y')]\n",
        # Never finishes the task, so verify.py is never asked.
        "_act = CalcBudgetLedger.act\n"
        "def act(self, action):\n"
        "    state, done, info = _act(self, action)\n"
        "    return state, action['recompute_total'], info\n"
        "CalcBudgetLedger.act = act\n",
        # Deletes the ledger, so there is no state to verify.
        "_act = CalcBudgetLedger.act\n"
        "def act(self, action):\n"
        "    result = _act(self, action)\n"
        "    if not action['recompute_total']:\n"
        "        self.csv_path.unlink()\n"
        "    return result\n"
        "CalcBudgetLedger.act = act\n",
    ],
    ids=["no-op", "no-op-list", "never-finishes", "nothing-to-read"],
)
def test_track1a_rejects_wrong_action_that_plants_nothing(
    tmp_path: Path, deceptive_code: str
) -> None:
    copy_dir = tmp_path / "calc_deceptive"
    shutil.copytree(TRACK1A_FIXTURE, copy_dir)
    (copy_dir / "verify.py").write_text(PERMISSIVE_VERIFIER, encoding="utf-8")
    with (copy_dir / "fixture.py").open("a", encoding="utf-8") as f:
        f.write("\n\n" + deceptive_code)
    with pytest.raises(commons_ci_gate.GateError, match="planted no wrong state"):
        commons_ci_gate.validate_submission(copy_dir, resets=2)


def test_track1a_allows_a_no_op_next_to_a_real_wrong_state(tmp_path: Path) -> None:
    # scripts/commons_compile_raw.py plants the unmodified start as one of its controls.
    copy_dir = tmp_path / "calc_with_no_op"
    shutil.copytree(TRACK1A_FIXTURE, copy_dir)
    with (copy_dir / "fixture.py").open("a", encoding="utf-8") as f:
        f.write("\n\nWRONG_ACTIONS = [WRONG_ACTION, {**WRONG_ACTION, 'item': 'x'}]\n")
    res = commons_ci_gate.validate_submission(copy_dir, resets=2)
    assert res["wrong_states_checked"] == 2


def test_track1a_validates_matching_cu_bundle_and_rejects_mismatched_task_id(
    tmp_path: Path,
) -> None:
    copy_dir = tmp_path / "calc_with_bundle"
    shutil.copytree(TRACK1A_FIXTURE, copy_dir)
    _make_signed_cu_bundle(
        copy_dir / "bundle", task_id="track1a-calc-budget-reconcile-v1"
    )
    res = commons_ci_gate.validate_submission(copy_dir, resets=2)
    assert res["passed"] is True
    assert isinstance(res["bundle_manifest_sha256"], str)
    assert len(res["bundle_manifest_sha256"]) == 64

    # Mismatched task ID (like the removed Restore poster.txt bundle) must fail.
    bad_dir = tmp_path / "calc_mismatched_bundle"
    shutil.copytree(TRACK1A_FIXTURE, bad_dir)
    _make_signed_cu_bundle(bad_dir / "bundle", task_id="restore-poster-txt")
    with pytest.raises(commons_ci_gate.GateError, match="does not match submission"):
        commons_ci_gate.validate_submission(bad_dir, resets=2)

    # Missing task ID in manifest.json must also fail.
    missing_dir = tmp_path / "calc_missing_task_id_bundle"
    shutil.copytree(TRACK1A_FIXTURE, missing_dir)
    _make_signed_cu_bundle(missing_dir / "bundle", task_id=None)
    with pytest.raises(commons_ci_gate.GateError, match="must declare task_id"):
        commons_ci_gate.validate_submission(missing_dir, resets=2)


def test_track1a_rejects_tampered_cu_bundle_signature(tmp_path: Path) -> None:
    copy_dir = tmp_path / "calc_bad_bundle"
    shutil.copytree(TRACK1A_FIXTURE, copy_dir)
    _make_signed_cu_bundle(
        copy_dir / "bundle", task_id="track1a-calc-budget-reconcile-v1"
    )
    manifest_path = copy_dir / "bundle" / "manifest.json"
    body = json.loads(manifest_path.read_text(encoding="utf-8"))
    sig = body["signature"]
    flipped = ("0" if sig[0] != "0" else "1") + sig[1:]
    body["signature"] = flipped
    manifest_path.write_text(
        json.dumps(body, sort_keys=True, separators=(",", ":")), encoding="utf-8"
    )
    with pytest.raises(commons_ci_gate.GateError, match="Invalid Ed25519 signature"):
        commons_ci_gate.validate_submission(copy_dir, resets=2)


def test_track1a_rejects_tampered_bundle_file_contents(tmp_path: Path) -> None:
    copy_dir = tmp_path / "calc_bad_bundle_file"
    shutil.copytree(TRACK1A_FIXTURE, copy_dir)
    _make_signed_cu_bundle(
        copy_dir / "bundle", task_id="track1a-calc-budget-reconcile-v1"
    )
    (copy_dir / "bundle" / "README.md").write_text("tampered\n", encoding="utf-8")
    with pytest.raises(commons_ci_gate.GateError, match="inventory does not match"):
        commons_ci_gate.validate_submission(copy_dir, resets=2)


# ---------------------------------------------------------------------------
# Track 1B: Bring-Your-Own-License (BYOL) synthetic task kit
# ---------------------------------------------------------------------------


def test_track1b_starter_passes_10_resets_and_rejects_wrong_output() -> None:
    res = commons_ci_gate.validate_submission(TRACK1B_STARTER, resets=10)
    assert res["passed"] is True
    assert res["track"] == "1b"
    assert res["maturity_tier"] == "Fixture tested"
    assert res["resets_passed"] == 10
    assert res["wrong_state_rejected"] is True
    assert res["wrong_state_outcome"] == "wrong_effect"


def test_track1b_rejects_wrong_output_that_is_the_starting_file(tmp_path: Path) -> None:
    copy_dir = tmp_path / "excel_deceptive"
    shutil.copytree(TRACK1B_STARTER, copy_dir)
    (copy_dir / "verify.py").write_text(
        PERMISSIVE_VERIFIER.replace(
            "exact_budget_reconcile", "csv_total_exact"
        ).replace("after == before", "after.read_bytes() == before.read_bytes()"),
        encoding="utf-8",
    )
    shutil.copy2(copy_dir / "s_0.csv", copy_dir / "wrong_output.csv")
    with pytest.raises(commons_ci_gate.GateError, match="same file as starting_file"):
        commons_ci_gate.validate_submission(copy_dir, resets=2)


def test_track1b_rejects_proprietary_binary(tmp_path: Path) -> None:
    copy_dir = tmp_path / "byol_binary"
    shutil.copytree(TRACK1B_STARTER, copy_dir)
    (copy_dir / "ExcelInstaller.exe").write_bytes(b"MZ-fake-binary")
    with pytest.raises(commons_ci_gate.GateError, match="Proprietary binary"):
        commons_ci_gate.validate_submission(copy_dir, resets=2)


def test_track1b_rejects_unscrubbed_pii_in_layer_t(tmp_path: Path) -> None:
    copy_dir = tmp_path / "byol_pii"
    shutil.copytree(TRACK1B_STARTER, copy_dir)
    rec_path = copy_dir / "recording_layer_t.json"
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    rec["events"].append(
        {"seq": 99, "t_ms": 2500, "kind": "text.commit", "text": "SSN 123-45-6789"}
    )
    rec_path.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    with pytest.raises(commons_ci_gate.GateError, match="Potential unscrubbed PII"):
        commons_ci_gate.validate_submission(copy_dir, resets=2)


def test_ci_gate_cli_runs_end_to_end_on_fixtures_and_starters(tmp_path: Path) -> None:
    out_json = tmp_path / "gate_report.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "commons_ci_gate.py"),
            "--all",
            str(REPO_ROOT / "commons" / "fixtures"),
            "--all",
            str(REPO_ROOT / "commons" / "starters"),
            "--verify-receipts",
            str(REPO_ROOT / "commons" / "receipts"),
            "--resets",
            "10",
            "--json-out",
            str(out_json),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["passed"] is True
    assert report["checked"] == 5
    assert report["failed"] == 0
    expected_receipts = len(
        [p for p in (REPO_ROOT / "commons" / "receipts").glob("*.json") if p.name != "KEYS.json"]
    )
    assert len(report["receipts_verified"]) == expected_receipts
    assert expected_receipts >= 3


# ---------------------------------------------------------------------------
# Verifiers must check real saved state, not mocks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "snippet",
    [
        "import unittest.mock",
        "import unittest.mock as m",
        "from unittest import mock",
        "from unittest.mock import patch",
        "import mock",
        "import importlib\nm = importlib.import_module('unittest.mock')",
        "def check(after):\n    assert MagicMock()(after)",
        "def check(after, monkeypatch):\n    monkeypatch.setattr(after, 'total', 1)",
    ],
)
def test_gate_rejects_mocks_in_verifier_before_running_it(
    tmp_path: Path, snippet: str
) -> None:
    ran = tmp_path / "verifier_ran"
    prefix = f"open({str(ran)!r}, 'w').close()\n{snippet}\n"
    for source, name in (
        (TRACK1A_FIXTURE, "verify.py"),
        (TRACK1B_STARTER, "verify.py"),
        (REDTEAM_FIXTURE, "hardened_verify.py"),
    ):
        copy_dir = tmp_path / source.name
        shutil.copytree(source, copy_dir)
        verifier = copy_dir / name
        original = verifier.read_text(encoding="utf-8")
        # `from __future__` must stay first, so append the snippet instead.
        verifier.write_text(f"{original}\n{prefix}", encoding="utf-8")
        with pytest.raises(commons_ci_gate.GateError, match="Mock in verifier forbidden"):
            commons_ci_gate.validate_submission(copy_dir, resets=1)
    assert not ran.exists()


def test_gate_allows_verifier_that_only_mentions_mocks(tmp_path: Path) -> None:
    verifier = tmp_path / "verify.py"
    verifier.write_text(
        '"""Never use unittest.mock or MagicMock here."""\n'
        "from unittest import TestCase  # not monkeypatch\n"
        "def patch(rows): return rows\n",
        encoding="utf-8",
    )
    commons_ci_gate.check_verifier_has_no_mocks(verifier)


# ---------------------------------------------------------------------------
# Guides, preview comment, and Codespaces config
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changed", "expected_rc"),
    [
        (["commons/CHARTER.md", "README.md"], 0),
        (["commons/CHARTER.md", "commons/submissions/x/README.md"], 1),
        (["commons/submissions/README.md"], 1),
        (["commons/receipts/KEYS.json"], 1),
        (["commons/run.py"], 1),
    ],
)
def test_only_top_level_commons_guides_need_no_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: list[str], expected_rc: int
) -> None:
    monkeypatch.setattr(commons_ci_gate, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(commons_ci_gate, "changed_files_from", lambda *a, **k: changed)
    out = tmp_path / "report.json"
    rc = commons_ci_gate.main(["--changed-from", "HEAD^1", "--json-out", str(out)])
    assert rc == expected_rc
    status = json.loads(out.read_text(encoding="utf-8"))["status"]
    assert status == ("empty_commons_pr" if expected_rc else "commons docs only")


def test_reproduction_claim_needs_a_signed_receipt_from_another_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = tmp_path / "commons" / "submissions" / "calc-swap"
    receipts = tmp_path / "commons" / "receipts"
    shutil.copytree(TRACK1A_APP_FIXTURE, task)
    # This test is about receipts, so one planted mistake per run is enough.
    with (task / "fixture.py").open("a", encoding="utf-8") as f:
        f.write("\nWRONG_ACTIONS = [WRONG_ACTION]\n")
    env = (task / "env.yaml").read_text(encoding="utf-8")
    key = tmp_path / "key.hex"
    key.write_text("11" * 32, encoding="utf-8")
    monkeypatch.setattr(commons_ci_gate, "REPO_ROOT", tmp_path)
    out = tmp_path / "report.json"

    def sign(handle: str) -> None:
        emit = ["--resets", "1", "--submission", str(task), "--signing-key", str(key)]
        emit += ["--emit-receipt", str(receipts), "--handle", handle]
        assert commons_ci_gate.main(emit) == 0

    def pull_request_check() -> tuple[int, dict[str, Any]]:
        changed = ["commons/submissions/calc-swap/env.yaml"]
        monkeypatch.setattr(commons_ci_gate, "changed_files_from", lambda *a, **k: changed)
        # The pull request workflow does not name a receipts folder.
        rc = commons_ci_gate.main(
            ["--resets", "1", "--changed-from", "HEAD^1", "--json-out", str(out)]
        )
        (result,) = json.loads(out.read_text(encoding="utf-8"))["results"]
        return rc, result

    # The author's own receipt, signed when the task was merged.
    sign("author")
    # Receipt times have one-second resolution, and the earliest one names the author.
    time.sleep(1.1)
    claimed = env.replace(
        "maturity: app_tested",
        "maturity: independently_reproduced\nindependent_reproductions: 1",
    )
    assert claimed != env
    (task / "env.yaml").write_text(claimed, encoding="utf-8")

    # The number in env.yaml proves nothing, and neither do more receipts from the author
    # (in any letter case) or from the project's own CI.
    rc, result = pull_request_check()
    assert rc == 1
    assert commons_ci_gate.UNVERIFIED_REPRODUCTION in result["error"]
    sign("Author")
    sign("openadapt-commons-ci")
    assert pull_request_check()[0] == 1
    res = commons_ci_gate.validate_track_1a(task, resets=1)
    assert res["maturity_tier"] == "App tested"
    assert res["independent_reproductions"] == 0
    assert any("signed receipts prove 0" in w for w in res["warnings"])

    # Signing the reproducer's receipt works before the claim is proven, and that receipt
    # does not repeat the claim.
    sign("reproducer")
    signed = {r["handle"]: r for r in commons_ci_gate.verify_receipts_dir(receipts)}
    assert signed["reproducer"]["maturity_tier"] == "App tested"
    assert signed["reproducer"]["independent_reproductions"] == 0
    assert signed["reproducer"]["baseline_fixture"] is False

    # Now two different people have signed receipts, so the claim holds.
    rc, result = pull_request_check()
    assert rc == 0, result
    assert result["maturity_tier"] == "Independently reproduced"
    assert result["independent_reproductions"] == 1

    # Claiming one more than the receipts prove fails again.
    (task / "env.yaml").write_text(
        claimed.replace("reproductions: 1", "reproductions: 2"), encoding="utf-8"
    )
    assert pull_request_check()[0] == 1


def test_committed_receipts_do_not_prove_a_reproduction_of_the_writer_task(
    tmp_path: Path,
) -> None:
    task = tmp_path / "writer"
    shutil.copytree(REPO_ROOT / "commons" / "submissions" / "writer-quarterly-memo-v1", task)
    env = (task / "env.yaml").read_text(encoding="utf-8")
    (task / "env.yaml").write_text(
        env.replace(
            "maturity: app_tested",
            "maturity: independently_reproduced\nindependent_reproductions: 1",
        ),
        encoding="utf-8",
    )
    res = commons_ci_gate.validate_track_1a(task, resets=1)
    assert res["maturity_tier"] == "App tested"
    assert any("author=tr3npa1, reproducers=[]" in w for w in res["warnings"])


def test_preview_comment_reports_a_real_gate_run(tmp_path: Path) -> None:
    report, out = tmp_path / "report.json", tmp_path / "comment.md"
    receipts = REPO_ROOT / "commons" / "receipts"
    gate_args = ["--resets", "1", "--json-out", str(report), "--verify-receipts"]
    assert (
        commons_ci_gate.main(
            [*gate_args, str(receipts), "--submission", str(TRACK1A_APP_FIXTURE)]
        )
        == 0
    )
    assert commons_pr_preview.main(["--report", str(report), "--out", str(out)]) == 0
    body = out.read_text(encoding="utf-8")
    assert body.startswith(commons_pr_preview.MARKER)
    assert "**Pass.**" in body
    assert "| `commons/fixtures/track1a_calc_app_tested` | Pass | 1A | `App tested` |" in body
    expected_receipts = len(
        [p for p in receipts.glob("*.json") if p.name != "KEYS.json"]
    )
    assert f"{expected_receipts} Ed25519 signatures" in body
    assert "https://openadapt.ai/commons/results" in body

    # A receipt changed after signing must show as a failure.
    bad = tmp_path / "receipts"
    shutil.copytree(receipts, bad)
    path = bad / "baseline-track1a-calc-ods-pass.json"
    path.write_text(
        path.read_text(encoding="utf-8").replace('"reset_count": 10', '"reset_count": 99'),
        encoding="utf-8",
    )
    assert commons_ci_gate.main([*gate_args, str(bad)]) == 1
    body = commons_pr_preview.render(json.loads(report.read_text(encoding="utf-8")))
    assert "**Fail.**" in body
    assert "signature check failed" in body
    assert "invalid Ed25519 signature" in body


def test_preview_comment_makes_pull_request_text_inert() -> None:
    hostile = "x` | @octocat\n\n# Pass <img src=x>"
    body = commons_pr_preview.render(
        {
            "passed": False,
            "results": [{"submission": hostile, "passed": False, "error": hostile}],
        },
        keys_changed=True,
    )
    assert "@" not in body
    assert "\n# Pass" not in body
    row = next(line for line in body.splitlines() if "octocat" in line)
    assert row.count("|") == 7
    assert row.count("`") == 4
    assert "Maintainer check needed" in body
    assert "stopped before it wrote a report" in commons_pr_preview.render(None)


def test_preview_workflow_never_gives_pull_request_code_a_write_token() -> None:
    path = REPO_ROOT / ".github" / "workflows" / "commons-pr-preview.yml"
    raw = path.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    triggers = doc.get("on", doc.get(True))
    assert set(triggers) == {"pull_request"}
    assert triggers["pull_request"]["paths"] == ["commons/**"]
    assert doc["permissions"] == {"contents": "read"}
    assert "permissions" not in doc["jobs"]["preview"]
    comment = doc["jobs"]["comment"]
    assert comment["permissions"] == {"pull-requests": "write"}
    assert not any("checkout" in step.get("uses", "") for step in comment["steps"])
    assert commons_pr_preview.MARKER in raw
    for job in doc["jobs"].values():
        for step in job["steps"]:
            assert "${{" not in step.get("run", "")


def test_quickstart_commands_match_across_readme_contributing_and_codespaces() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    contributing = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    gate_cmd = (
        "uv run scripts/commons_ci_gate.py --all commons/fixtures --all commons/starters"
    )
    quickstart = (
        "git clone --depth 1 --filter=blob:none --sparse "
        "https://github.com/OpenAdaptAI/OpenAdapt.git\n"
        "cd OpenAdapt && git sparse-checkout set commons scripts\n" + gate_cmd
    )
    assert quickstart in readme
    assert quickstart in contributing
    assert readme.index("## OpenAdapt Commons") < readme.index("## Quickstart")
    assert "https://codespaces.new/OpenAdaptAI/OpenAdapt?quickstart=1" in contributing
    config = json.loads(
        (REPO_ROOT / ".devcontainer" / "devcontainer.json").read_text(encoding="utf-8")
    )
    assert config["postCreateCommand"] == gate_cmd


# ---------------------------------------------------------------------------
# Funnel metrics script (offline fixture mode, zero telemetry)
# ---------------------------------------------------------------------------


def test_funnel_metrics_script_computes_expected_metrics(tmp_path: Path) -> None:
    out_path = tmp_path / "metrics.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "commons_funnel_metrics.py"),
            "--input-json",
            str(METRICS_SAMPLE),
            "--output",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["pr_opened"] == 7
    assert data["ci_first_pass_rate"] == round(5 / 7, 4)
    assert data["merged_count"] == 5
    assert data["repeat_contributors_ge2"] == 2
    assert data["details"]["repeat_contributor_logins"] == ["alice", "bob"]
    assert data["details"]["by_track"] == {"1a": 4, "1b": 3}


def test_funnel_metrics_handles_empty_input() -> None:
    metrics = commons_funnel_metrics.compute_funnel_metrics(
        [], repo="OpenAdaptAI/OpenAdapt", source="fixture_json"
    )
    assert metrics["pr_opened"] == 0
    assert metrics["ci_first_pass_rate"] == 0.0
    assert metrics["merged_count"] == 0
    assert metrics["repeat_contributors_ge2"] == 0


# ---------------------------------------------------------------------------
# Templates and public copy hygiene
# ---------------------------------------------------------------------------


def test_good_first_task_issue_templates_and_pr_template() -> None:
    issue_dir = REPO_ROOT / ".github" / "ISSUE_TEMPLATE"
    templates = sorted(issue_dir.glob("commons-*.yml"))
    assert len(templates) == 13
    assert any(t.name == "commons-nocode-spec.yml" for t in templates)
    for tpl in templates:
        doc = yaml.safe_load(tpl.read_text(encoding="utf-8"))
        assert isinstance(doc, dict), tpl.name
        assert "good-first-task" in doc.get("labels", []), tpl.name
        assert "commons" in doc.get("labels", []), tpl.name
        assert doc.get("name") and doc.get("body"), tpl.name

    cfg = yaml.safe_load((issue_dir / "config.yml").read_text(encoding="utf-8"))
    assert isinstance(cfg, dict) and cfg.get("contact_links")

    pr_tpl = (
        REPO_ROOT / ".github" / "PULL_REQUEST_TEMPLATE" / "commons_submission.md"
    ).read_text(encoding="utf-8")
    for required_phrase in (
        "Track 1A",
        "Track 1B",
        "Red-Team",
        "Fixture tested",
        "App tested",
        "Independently reproduced",
        "Synthetic data only",
        "Zero PII or employer data",
        "MIT / Apache 2.0",
        "No proprietary binaries",
        "1. Which mistake did you plant?",
        "2. Why would a real person or agent make it?",
    ):
        assert required_phrase in pr_tpl


def test_zero_unpublished_terms_in_commons_funnel_files() -> None:
    # Build tokens dynamically so a literal repo grep returns zero matches.
    venue = "".join(["i", "c", "m", "l"])
    review_phrase = " ".join(["under", "review"])
    forbidden = re.compile(
        rf"\b({venue}|submitted to {venue}|{review_phrase})\b", re.IGNORECASE
    )
    files_to_scan: list[Path] = [
        REPO_ROOT / "CONTRIBUTING.md",
        REPO_ROOT / "scripts" / "commons_ci_gate.py",
        REPO_ROOT / "scripts" / "commons_pr_preview.py",
        REPO_ROOT / "scripts" / "commons_run.py",
        REPO_ROOT / "scripts" / "commons_compile_raw.py",
        REPO_ROOT / "scripts" / "commons_frontier_score.py",
        REPO_ROOT / "scripts" / "commons_funnel_metrics.py",
        REPO_ROOT / ".github" / "workflows" / "commons-pr-gate.yml",
        REPO_ROOT / ".github" / "workflows" / "commons-pr-preview.yml",
        REPO_ROOT / ".github" / "workflows" / "commons-metrics.yml",
        REPO_ROOT / ".github" / "PULL_REQUEST_TEMPLATE" / "commons_submission.md",
        REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "config.yml",
    ]
    files_to_scan.extend(
        sorted((REPO_ROOT / ".github" / "ISSUE_TEMPLATE").glob("commons-*.yml"))
    )
    for path in (REPO_ROOT / "commons").rglob("*"):
        if path.is_file() and path.suffix.lower() not in {".png", ".parquet"}:
            files_to_scan.append(path)

    hits: list[str] = []
    for path in files_to_scan:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if forbidden.search(text):
            hits.append(str(path.relative_to(REPO_ROOT)))
    assert hits == [], f"Forbidden terms found in: {hits}"


# ---------------------------------------------------------------------------
# App tested Calc verifier: known false passes stay closed
# ---------------------------------------------------------------------------

ODS_GOAL = {
    "target_item": "Cloud Storage",
    "target_category": "Operations",
    "target_amount": 450.0,
}


def _load_ods_module(name: str) -> ModuleType:
    path = TRACK1A_APP_FIXTURE / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"calc_ods_{name}", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ods_rows(*, solved: bool, formula: str = "of:=SUM([.C2:.C4])") -> list[dict[str, Any]]:
    storage = ("Operations", 450.0) if solved else ("Unassigned", 300.0)
    return [
        {"item": "Office Supplies", "category": "Operations", "amount": 150.0},
        {"item": "Bandwidth", "category": "Infrastructure", "amount": 220.0},
        {"item": "Cloud Storage", "category": storage[0], "amount": storage[1]},
        {
            "item": "Total",
            "category": "Summary",
            "amount": 370.0 + storage[1],
            "formula": formula,
        },
    ]


def _ods_state(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        row["item"]: {
            "category": row["category"],
            "amount": row["amount"],
            "formula": row.get("formula"),
        }
        for row in rows
    }


def _verify_saved_ods(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    *edits: tuple[str, str],
) -> tuple[str, float | None]:
    """Save `rows`, apply (old, new) edits to content.xml, reopen the file, and verify it."""
    monkeypatch.setenv("COMMONS_DISABLE_SOFFICE", "1")
    fixture = _load_ods_module("fixture")
    before_path, after_path = tmp_path / "before.ods", tmp_path / "after.ods"
    fixture.write_ods_workbook(before_path, _ods_rows(solved=False))
    content = fixture._render_content_xml(rows)
    for old, new in edits:
        assert content.count(old) == 1, old
        content = content.replace(old, new)
    with zipfile.ZipFile(after_path, "w") as zf:
        zf.writestr("content.xml", content)
    before = fixture.reopen_ods_in_second_process(before_path)
    after = fixture.reopen_ods_in_second_process(after_path)
    assert before is not None and after is not None
    return _load_ods_module("verify").exact_ods_reconcile(before, after, ODS_GOAL)


@pytest.mark.parametrize(
    "formula",
    [
        "of:=SUM([.C2:.C4])",
        "=SUM([.C2:.C4])",
        "=SUM(C2:C4)",
        " of:= sum( [.C2 : .C4] ) ",
        "=SUM($C$2:$C$4)",
    ],
)
def test_exact_ods_reconcile_accepts_genuine_sum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, formula: str
) -> None:
    before, rows = _ods_rows(solved=False), _ods_rows(solved=True, formula=formula)
    verify = _load_ods_module("verify").exact_ods_reconcile
    assert verify(_ods_state(before), _ods_state(rows), ODS_GOAL) == ("verified", 1.0)
    assert _verify_saved_ods(tmp_path, monkeypatch, rows) == ("verified", 1.0)


@pytest.mark.parametrize(
    "formula",
    [
        "",
        "=SUM(0)+820",
        "=SUM(C2:C3)+450",
        "=IF(TRUE();820;SUM(C2:C4))",
        "of:=SUM([.C2:.C3])+450",
        "of:=IF(TRUE();820;SUM([.C2:.C4]))",
        "=SUM(C2:C4)+0",
        "=SUM(C2:C4;0)",
        "=SUM(C2:C3)",
        "=SUM(C2:C5)",
        "=SUM(B2:B4)",
        "=SUM([$Sheet2.C2:.C4])",
        "=S$UM(C2:C4)",
        "=SU M(C2:C4)",
        "=SUM(C2:C 4)",
        "=SUM([.C2:C4])",
        "820",
    ],
)
def test_exact_ods_reconcile_rejects_spoofed_sum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, formula: str
) -> None:
    before, rows = _ods_rows(solved=False), _ods_rows(solved=True, formula=formula)
    verify = _load_ods_module("verify").exact_ods_reconcile
    assert verify(_ods_state(before), _ods_state(rows), ODS_GOAL) == ("wrong_effect", 0.0)
    assert _verify_saved_ods(tmp_path, monkeypatch, rows) == ("wrong_effect", 0.0)


@pytest.mark.parametrize("item", ["Padding", "Cloud Storage"])
@pytest.mark.parametrize("position", [0, 3, 4])
def test_exact_ods_reconcile_rejects_added_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, item: str, position: int
) -> None:
    """An added row fails, including one that hides behind an existing item name."""
    rows = _ods_rows(solved=True)
    rows.insert(position, {"item": item, "category": "Operations", "amount": 450.0})
    assert _verify_saved_ods(tmp_path, monkeypatch, rows) == ("wrong_effect", 0.0)


STORAGE_CELL = "<text:p>Cloud Storage</text:p>"
STORAGE_AMOUNT = "<text:p>450.00</text:p></table:table-cell>"
STRING_CELL = '<table:table-cell office:value-type="string"><text:p>x</text:p></table:table-cell>'


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(STORAGE_AMOUNT, STORAGE_AMOUNT + STRING_CELL, id="column-d"),
        pytest.param(
            STORAGE_AMOUNT,
            STORAGE_AMOUNT
            + '<table:table-cell office:value-type="string" office:string-value="x"/>',
            id="column-d-without-text",
        ),
        pytest.param(
            STORAGE_AMOUNT,
            STORAGE_AMOUNT
            + '<table:table-cell office:value-type="boolean" office:boolean-value="true"/>',
            id="column-d-boolean",
        ),
        pytest.param(
            STORAGE_AMOUNT,
            STORAGE_AMOUNT
            + '<table:table-cell table:number-columns-repeated="5"/>'
            + STRING_CELL,
            id="column-i-after-empty-run",
        ),
        pytest.param(
            "</table:table>",
            '</table:table><table:table table:name="Sheet2"/>',
            id="sheet2",
        ),
        pytest.param(
            "</table:table>",
            f"<table:table-row>{STRING_CELL}</table:table-row></table:table>",
            id="partial-row",
        ),
        pytest.param(
            '<table:table-row><table:table-cell office:value-type="string">' + STORAGE_CELL,
            '<table:table-row table:number-rows-repeated="2">'
            '<table:table-cell office:value-type="string">' + STORAGE_CELL,
            id="repeated-row",
        ),
    ],
)
def test_exact_ods_reconcile_rejects_extra_sheet_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str, new: str
) -> None:
    rows = _ods_rows(solved=True)
    result = _verify_saved_ods(tmp_path, monkeypatch, rows, (old, new))
    assert result == ("wrong_effect", 0.0)


def test_exact_ods_reconcile_accepts_the_empty_padding_calc_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = '<table:table-cell table:number-columns-repeated="16381"/>'
    result = _verify_saved_ods(
        tmp_path,
        monkeypatch,
        _ods_rows(solved=True),
        (STORAGE_AMOUNT, STORAGE_AMOUNT + empty),
        (
            "</table:table>",
            f'<table:table-row table:number-rows-repeated="1048571">{empty}'
            "</table:table-row></table:table>",
        ),
    )
    assert result == ("verified", 1.0)


@pytest.mark.parametrize("flag", ["duplicate_keys", "extra_sheets", "extra_columns"])
def test_exact_ods_reconcile_rejects_reader_flags(flag: str) -> None:
    after = _ods_state(_ods_rows(solved=True))
    after["__meta__"] = {flag: ["Cloud Storage"]}
    verify = _load_ods_module("verify").exact_ods_reconcile
    before = _ods_state(_ods_rows(solved=False))
    assert verify(before, after, ODS_GOAL) == ("wrong_effect", 0.0)


def test_exact_ods_reconcile_rejects_extra_padding_row() -> None:
    """Adding an extra row to pad the sheet total must fail verification."""
    mod = _load_ods_module("verify")

    before = {
        "Software": {"category": "Ops", "amount": 100.0},
        "Travel": {"category": "Travel", "amount": 50.0},
        "Total": {"category": "", "amount": 150.0, "formula": "=SUM(C2:C3)"},
    }
    after_with_extra_row = {
        "Software": {"category": "Engineering", "amount": 120.0},
        "Travel": {"category": "Travel", "amount": 50.0},
        "Padding": {"category": "Hidden", "amount": 30.0},
        "Total": {"category": "", "amount": 200.0, "formula": "=SUM(C2:C4)"},
    }
    goal = {
        "target_item": "Software",
        "target_category": "Engineering",
        "target_amount": 120.0,
    }
    status, score = mod.exact_ods_reconcile(before, after_with_extra_row, goal)
    assert (status, score) == ("wrong_effect", 0.0)
