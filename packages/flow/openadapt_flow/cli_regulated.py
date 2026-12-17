"""Bind a machine's regulated policy to Flow's existing execution gates."""

from __future__ import annotations

import argparse
import os
from collections.abc import Iterator
from contextlib import contextmanager

from openadapt_flow._regulated_policy import (
    LOCKS,
    RegulatedModeError,
    is_regulated_mode,
)
from openadapt_flow.cli_tasks import translate


@contextmanager
def regulated_invocation(raw: list[str]) -> Iterator[list[str]]:
    """Lock before prewarming or parsing. Restore the embedding process on exit."""
    if not is_regulated_mode(raw):
        yield raw
        return
    end = raw.index("--") if "--" in raw else len(raw)
    head = [arg for arg in raw[:end] if arg != "--regulated"]
    routed = translate(head)
    command = routed[0] if routed else ""
    if command in {"push", "pull", "login", "report-break", "attach-seal"}:
        raise RegulatedModeError(
            f"Regulated mode blocks Cloud access through {command}. Use local files."
        )
    for arg in routed:
        flag = arg.partition("=")[0]
        if flag in {
            "--no-scrub",
            "--i-accept-unscrubbed",
            "--no-egress-block",
            "--no-encrypt",
            "--upload",
            "--no-require-approval",
            "--no-approval",
            "--live",
        } or (
            command in {"run", "resume"}
            and flag in {"--report", "--cloud-execution-id", "--execute-url"}
        ):
            raise RegulatedModeError(
                f"Regulated mode blocks {flag}. Remove it to keep local privacy and approval controls."
            )
    if command in {"demo", "tutorial", "replay"} and not {"-h", "--help"}.intersection(
        head
    ):
        raise RegulatedModeError(
            "Regulated mode requires a governed run. Use 'openadapt flow run' with a deployment config."
        )
    if command == "run":
        # For a new run the equivalent of resume's --require-approval is
        # --approval-mode each_item. Do not pass resume syntax to argparse.
        head = [arg for arg in head if arg != "--require-approval"]
    previous = {key: os.environ.get(key) for key in LOCKS}
    try:
        os.environ.update(LOCKS)
        yield head + raw[end:]
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def enforce_execution(args: argparse.Namespace) -> None:
    """Apply before any handler can read a deployment config or start work."""
    if os.environ.get("OPENADAPT_REGULATED_MODE") != "1":
        return
    if getattr(args, "no_encrypt", False):
        raise RegulatedModeError(
            "Regulated mode requires encryption. Remove --no-encrypt."
        )
    if args.command not in {"run", "resume", "record", "compile"}:
        return
    from openadapt_flow.execution_profiles import ExecutionProfile
    from openadapt_flow.offline_seal import signer_for

    profile = ExecutionProfile.REGULATED.value
    if getattr(args, "profile", None) not in (None, profile):
        raise RegulatedModeError("Regulated mode requires --profile regulated.")
    if getattr(args, "approval_mode", None) not in (None, "each_item"):
        raise RegulatedModeError("Regulated mode requires --approval-mode each_item.")
    if args.command in {"record", "run"}:
        args.profile = profile
    if args.command in {"run", "resume"}:
        args._regulated = True
        args.require_approval = True
        args.approval_mode = "each_item"
    try:
        signer_for()
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        raise RegulatedModeError(
            "Regulated mode needs an Ed25519 signing key. Run 'openadapt trust init' "
            "or configure OPENADAPT_SEAL_KEY."
        ) from None


def resume_approval_mode(args: argparse.Namespace, authorization):
    """Resolve approval mode on resume while enforcing regulated-profile admission."""
    from openadapt_flow.approval_mode.model import resolve_approval_mode

    if (
        getattr(args, "_regulated", False)
        and getattr(authorization, "execution_profile", None) != "regulated"
    ):
        print(
            "Resume REFUSED: regulated mode requires a run admitted under the regulated profile."
        )
        return 3
    requested = getattr(args, "approval_mode", None)
    retained = getattr(authorization, "approval_mode", None)
    if retained is not None:
        if requested is not None and requested != retained:
            print(
                f"Resume REFUSED: this run was admitted in the {retained} approval "
                f"mode, not {requested}. Nothing was executed."
            )
            return 3
        return resolve_approval_mode(retained)
    profile = getattr(authorization, "execution_profile", None)
    if profile in {"standard", "regulated"} or requested is not None:
        return resolve_approval_mode(requested)
    return None


def run_cli_regulated(argv, dispatch, record_check_proof_source) -> int:
    """Wrap Flow CLI dispatch with regulated mode locks and refusal handling."""
    import sys

    try:
        raw_argv = list(sys.argv[1:] if argv is None else argv)
        with regulated_invocation(raw_argv) as raw:
            return dispatch(raw, record_check_proof_source)
    except RegulatedModeError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
