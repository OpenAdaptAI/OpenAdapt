"""End-to-end tests for the OpenAdapt Commons contributor funnel."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import commons_ci_gate  # noqa: E402
import commons_funnel_metrics  # noqa: E402

TRACK1A_FIXTURE = REPO_ROOT / "commons" / "fixtures" / "track1a_sample_calc_budget"
TRACK1A_STARTER = REPO_ROOT / "commons" / "starters" / "track1a"
TRACK1B_STARTER = REPO_ROOT / "commons" / "starters" / "track1b"
METRICS_SAMPLE = REPO_ROOT / "commons" / "fixtures" / "funnel_metrics_sample_prs.json"


# ---------------------------------------------------------------------------
# Track 1A: Open-source app cu.env/1.0 fixture
# ---------------------------------------------------------------------------


def test_track1a_fixture_passes_10_resets_and_rejects_wrong_state() -> None:
    res = commons_ci_gate.validate_submission(TRACK1A_FIXTURE, resets=10)
    assert res["passed"] is True
    assert res["track"] == "1a"
    assert res["resets_passed"] == 10
    assert res["wrong_state_rejected"] is True
    assert res["wrong_state_outcome"] == "wrong_effect"
    assert isinstance(res["bundle_manifest_sha256"], str)
    assert len(res["bundle_manifest_sha256"]) == 64


def test_track1a_starter_passes_10_resets() -> None:
    res = commons_ci_gate.validate_submission(TRACK1A_STARTER, resets=10)
    assert res["passed"] is True
    assert res["track"] == "1a"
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


def test_track1a_rejects_tampered_cu_bundle_signature(tmp_path: Path) -> None:
    copy_dir = tmp_path / "calc_bad_bundle"
    shutil.copytree(TRACK1A_FIXTURE, copy_dir)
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
    assert res["resets_passed"] == 10
    assert res["wrong_state_rejected"] is True
    assert res["wrong_state_outcome"] == "wrong_effect"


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
    assert report["checked"] == 3
    assert report["failed"] == 0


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


def test_twelve_good_first_task_issue_templates_and_pr_template() -> None:
    issue_dir = REPO_ROOT / ".github" / "ISSUE_TEMPLATE"
    templates = sorted(issue_dir.glob("commons-*.yml"))
    assert len(templates) == 12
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
        "Synthetic data only",
        "Zero PII or employer data",
        "MIT / Apache 2.0",
        "No proprietary binaries",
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
        REPO_ROOT / "scripts" / "commons_funnel_metrics.py",
        REPO_ROOT / ".github" / "workflows" / "commons-pr-gate.yml",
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
