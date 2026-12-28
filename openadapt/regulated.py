"""Enforce local privacy, egress and signing policy before command dispatch."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator, Mapping, MutableMapping, Sequence
from contextlib import contextmanager
from typing import Any

from openadapt._regulated_policy import (
    LOCKS,
    RegulatedModeError,
    is_regulated_mode,
    regulated_lock_path,
)

__all__ = [
    "RegulatedModeError",
    "apply_regulated_mode",
    "is_regulated_mode",
    "regulated_lock_path",
]

_BYPASS = {
    "--no-scrub",
    "--i-accept-unscrubbed",
    "--no-egress-block",
    "--no-encrypt",
    "--upload",
    "--no-require-approval",
    "--no-approval",
    "--live",
}
_SIGNING_HELP = (
    "An Ed25519 signing key is required. Run 'openadapt trust init' or "
    "configure OPENADAPT_SEAL_KEY. Unsigned receipts are disabled."
)


def required_signing_key(env: Mapping[str, str] | None = None) -> Any:
    """Open a configured key. Never create one or fall through a bad override."""
    env = os.environ if env is None else env
    try:
        if env.get("OPENADAPT_SEAL_KEY") or env.get("OPENADAPT_SEAL_KEY_FILE"):
            from openadapt_flow.offline_seal import signer_for
            from openadapt_flow.seal_keys import configured_spec

            if configured_spec(env) in (None, "generated"):
                raise ValueError
            return signer_for(env=env)
        from openadapt.trust_init import (
            default_trust_dir,
            load_private_key,
            load_public_key,
        )

        directory = default_trust_dir(env)
        key = load_private_key(directory)
        if key.public_key() != load_public_key(directory):
            raise ValueError
        return key
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        raise RegulatedModeError(_SIGNING_HELP) from None


def _check_command(args: list[str]) -> None:
    # Click consumes separators on native commands. Check the effective verb,
    # including the task aliases, without matching arbitrary option values.
    args = [arg for arg in args if arg not in {"--regulated", "--"}]
    if args[:1] == ["flow"]:
        args = args[1:]
    for token in args:
        flag = token.partition("=")[0]
        if flag in _BYPASS:
            raise RegulatedModeError(
                f"Regulated mode blocks {flag}. Remove it to keep scrubbing, "
                "encryption, approval and local-only processing enabled."
            )
    if args[:1] == ["verify"] and args[1:2] in (["seal"], ["receipt"]):
        args = args[1:]
    verb = args[0] if args else ""
    action = args[1] if len(args) > 1 else ""
    if (
        verb in {"login", "push", "pull", "report-break", "attach-seal"}
        or (verb == "agent" and action == "seal" and args[2:4] == ["keys", "pin"])
        or (verb == "setup" and action == "login")
        or (verb == "workflow" and action in {"push", "pull"})
        or (
            verb in {"seal", "receipt", "wrap"}
            and action in {"publish", "claim", "unpublish"}
        )
        or (verb in {"seal", "receipt"} and args[1:3] == ["keys", "pin"])
        or (
            verb in {"seal", "receipt", "verify"}
            and any(arg.lower().startswith(("https://", "http://")) for arg in args[1:])
        )
    ):
        raise RegulatedModeError(
            f"Regulated mode blocks Cloud access through {verb}. "
            "Use 'openadapt seal verify RUN_DIR' or 'openadapt seal export RUN_DIR' locally."
        )


def apply_regulated_mode(
    argv: Sequence[str] | None = None,
    env: MutableMapping[str, str] | None = None,
    *,
    verify_runtime: bool = True,
) -> bool:
    """Lock the supplied environment (the process by default) when enabled."""
    args = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if env is None else env
    if not is_regulated_mode(args, env):
        return False
    _check_command(args)
    command = [a for a in args if a not in {"--regulated", "--"}]
    local = tuple(command[:2]) in {
        ("trust", "init"),
        ("seal", "verify"),
        ("seal", "export"),
    }
    if verify_runtime and not local:
        required_signing_key(env)
    env.update(LOCKS)
    return True


@contextmanager
def regulated_dispatch(args: list[str], enabled: bool) -> Iterator[None]:
    """Keep process locks in effect through dispatch, including child processes."""
    import click

    argv = ["--regulated", *args] if enabled else args
    # Check flags owned by the launcher, never options of a wrapped process.
    if args[:1] == ["wrap"] and "--" in argv:
        argv = argv[: argv.index("--")]
    command = args[1:] if args[:1] == ["flow"] else args
    head = command[: command.index("--")] if "--" in command else command
    execute = bool(
        head and head[0] in {"run", "resume", "replay", "wrap", "record", "compile"}
    )
    previous = {key: os.environ.get(key) for key in LOCKS}
    try:
        active = apply_regulated_mode(
            argv, verify_runtime=execute and not {"-h", "--help"}.intersection(head)
        )
    except RegulatedModeError as exc:
        raise click.ClickException(
            f"Regulated mode stopped this command. {exc}"
        ) from None
    try:
        yield
    finally:
        if active:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
