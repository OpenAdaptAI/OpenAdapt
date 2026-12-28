#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml>=6.0", "cryptography>=42.0"]
# ///
"""App-tested runner for OpenAdapt Commons tasks (LibreOffice Calc .ods and open-app tasks).

Runs a Commons Track 1A task with:
- Clean per-seed resets and repeated-seed determinism verification.
- Real OpenDocument (.ods) creation, save, and second-process reopen verification:
  * `soffice` backend: launches headless LibreOffice (`soffice --headless`) with isolated
    `-env:UserInstallation` profiles for Process 1 (save/recalc) and Process 2 (reopen).
  * `docker` backend: also reopens one solved workbook with headless LibreOffice inside a
    `--network=none` container and verifies the copy it saved.
  * `ods-native` fallback: when LibreOffice is not installed locally, creates real `.ods`
    archives and reopens them in a second independent subprocess, printing exact install
    instructions for full `soffice` recalculation.
- Planted partial/wrong edit check (confirms `verify.py` rejects it).
- Optional canonical Ed25519-signed receipt emission (`--emit-receipt <out_dir>`).

Usage:
    uv run scripts/commons_run.py commons/fixtures/track1a_calc_app_tested
    uv run scripts/commons_run.py commons/fixtures/track1a_calc_app_tested --emit-receipt commons/receipts
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import commons_ci_gate as gate  # noqa: E402


def detect_libreoffice_binary() -> str | None:
    if os.environ.get("COMMONS_DISABLE_SOFFICE") == "1":
        return None
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found
    return None


def verify_docker_image_available(image: str) -> bool:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return False
    proc = subprocess.run(
        [docker_bin, "image", "inspect", image],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def run_docker_calc_reopen(image: str, ods_path: Path) -> Path:
    """Reopen and save a workbook with LibreOffice in a container that has no network.

    Copies files in and out instead of mounting a folder, because Docker often runs in a
    virtual machine that cannot see the host's temporary directory.
    """
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise gate.GateError("docker CLI not found on PATH for --backend docker")

    def docker(*args: str) -> str:
        proc = subprocess.run(
            [docker_bin, *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        if proc.returncode != 0:
            raise gate.GateError(f"docker {args[0]} failed: {proc.stderr.strip()}")
        return proc.stdout.strip()

    container = docker(
        "create", "--network=none", "--init", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", image,
        "soffice", "--headless", "--nologo", "--nodefault", "--nofirststartwizard",
        "-env:UserInstallation=file:///tmp/lo_profile",
        "--convert-to", "ods", "--outdir", "/tmp/reopened", f"/tmp/{ods_path.name}",
    )  # fmt: skip
    out_dir = ods_path.parent / "reopened"
    out_dir.mkdir(exist_ok=True)
    out_file = out_dir / ods_path.name
    try:
        docker("cp", str(ods_path), f"{container}:/tmp/{ods_path.name}")
        docker("start", "--attach", container)
        docker("cp", f"{container}:/tmp/reopened/{ods_path.name}", str(out_file))
    finally:
        docker("rm", "--force", container)
    return out_file


def _check_docker_reopen(task_dir: Path, image: str) -> None:
    """Solve the task once, reopen the saved workbook in `image`, and verify that copy."""
    env, fixture_mod, _spec = gate.load_track_1a_env(task_dir)
    reopen = getattr(fixture_mod, "reopen_ods_in_second_process", None)
    if not callable(reopen) or env._policy is None:
        raise gate.GateError("--backend docker supports only .ods Calc tasks")
    with env:
        observation, info = env.reset()
        before = env._before
        env._target.act(env._policy(observation, info))
        reopened = run_docker_calc_reopen(image, env._target.ods_path)
        outcome, reward = env._verify(before, reopen(reopened), env._goal)
    if outcome != "verified" or reward != 1.0:
        raise gate.GateError(
            f"The workbook reopened by LibreOffice in {image} failed verification: {outcome}"
        )


def run_task(
    task_dir: Path,
    *,
    resets: int = 10,
    backend: str = "auto",
    docker_image: str | None = None,
) -> dict[str, Any]:
    """Execute an App tested or Fixture tested Track 1A task and verify post-save reopen."""
    task_dir = task_dir.resolve()
    soffice_bin = detect_libreoffice_binary()
    fallback_note: str | None = None

    if backend == "soffice" and soffice_bin is None:
        raise gate.GateError(
            "Requested --backend soffice, but neither 'soffice' nor 'libreoffice' is on PATH. "
            "Install LibreOffice (macOS: `brew install --cask libreoffice`; "
            "Ubuntu: `sudo apt-get install libreoffice-calc`) or use --backend auto."
        )

    if backend == "docker":
        if not docker_image:
            raise gate.GateError("--backend docker requires --docker-image <image>")
        if not verify_docker_image_available(docker_image):
            raise gate.GateError(f"Docker image not found locally: {docker_image}")
    elif backend == "auto" and soffice_bin is None:
        fallback_note = (
            "LibreOffice (`soffice`) not found on PATH; ran real .ods creation and "
            "second-process reopen verification using the Python ODF subprocess reader. "
            "For full headless LibreOffice recalculation, install LibreOffice "
            "(macOS: `brew install --cask libreoffice`, Ubuntu: `sudo apt-get install "
            "libreoffice-calc`) or run with `--backend docker --docker-image <image>`."
        )

    prev_disable = os.environ.get("COMMONS_DISABLE_SOFFICE")
    if backend == "ods-native":
        os.environ["COMMONS_DISABLE_SOFFICE"] = "1"
    try:
        result = gate.validate_track_1a(task_dir, resets=resets)
    finally:
        if backend == "ods-native":
            if prev_disable is None:
                os.environ.pop("COMMONS_DISABLE_SOFFICE", None)
            else:
                os.environ["COMMONS_DISABLE_SOFFICE"] = prev_disable

    # Keep the backend the gate observed. The requested one is only a request.
    if backend == "soffice" and result["execution_backend"] != gate.BACKEND_LIBREOFFICE:
        raise gate.GateError(
            f"Requested --backend soffice, but the task ran on {result['execution_backend']}"
        )
    if backend == "docker":
        assert docker_image is not None
        _check_docker_reopen(task_dir, docker_image)
        result["docker_reopen_image"] = docker_image
    result["reopen_verified_second_process"] = True
    if fallback_note:
        result["backend_note"] = fallback_note
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        prog="commons_run.py",
        description="Run an App tested OpenAdapt Commons task with save + second-process reopen verification.",
    )
    parser.add_argument(
        "task_dir",
        type=Path,
        help="Path to the Track 1A task directory (e.g. commons/fixtures/track1a_calc_app_tested).",
    )
    parser.add_argument(
        "--resets",
        type=int,
        default=10,
        help="Number of consecutive clean resets to execute (default: 10).",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "soffice", "docker", "ods-native"),
        default="auto",
        help="Execution backend (default: auto).",
    )
    parser.add_argument(
        "--docker-image",
        help="Docker image containing LibreOffice (required when --backend docker).",
    )
    parser.add_argument(
        "--emit-receipt",
        type=Path,
        help="Directory to write an Ed25519-signed canonical receipt JSON.",
    )
    parser.add_argument(
        "--handle",
        default="openadapt-baseline",
        help="Contributor handle written to emitted receipts.",
    )
    parser.add_argument(
        "--source-pr-url",
        default="https://github.com/OpenAdaptAI/OpenAdapt/pulls",
        help="Pull request URL written to emitted receipts.",
    )
    parser.add_argument(
        "--signing-key",
        type=Path,
        help="Optional hex-encoded 32-byte Ed25519 private key file for signing receipts.",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        help="Write structured run summary JSON to this path.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        res = run_task(
            args.task_dir,
            resets=args.resets,
            backend=args.backend,
            docker_image=args.docker_image,
        )
    except Exception as exc:
        print(f"FAIL {args.task_dir}: {exc}", file=sys.stderr)
        return 1

    if res.get("backend_note"):
        print(f"NOTE: {res['backend_note']}")

    receipt_path: str | None = None
    if args.emit_receipt is not None:
        key = gate._load_or_generate_signing_key(args.signing_key)
        out = gate.emit_receipt_from_result(
            res,
            out_dir=args.emit_receipt,
            private_key=key,
            handle=args.handle,
            source_pr_url=args.source_pr_url,
        )
        receipt_path = str(out)
        res["receipt_path"] = receipt_path

    if args.json_out is not None:
        args.json_out.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")

    print(
        f"PASS [{res['maturity_tier']} | {res['execution_backend']}] "
        f"{args.task_dir} (task_id={res['task_id']}, resets={res['resets_passed']}, "
        f"wrong_state_rejected={res['wrong_state_rejected']})"
    )
    if receipt_path:
        print(f"RECEIPT: {receipt_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
