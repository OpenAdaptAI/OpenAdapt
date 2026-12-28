"""Local policy shared by three independently installable clients.

Keep this stdlib-only module identical in the launcher, Flow and Desktop.
The launcher's parity test checks the copies, including for frozen installs.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

LOCKS = {
    "OPENADAPT_REGULATED_MODE": "1",
    "OPENADAPT_FLOW_SCRUB": "on",
    "OPENADAPT_FLOW_SCRUB_IMAGES": "1",
    "OPENADAPT_FLOW_SEND_UNSCRUBBED": "",
    "OPENADAPT_FLOW_AT_REST": "strict",
    "OPENADAPT_ENCRYPT_AT_REST": "1",
    "OPENADAPT_LOCAL_SEAL": "on",
    "OPENADAPT_TELEMETRY": "0",
    "DO_NOT_TRACK": "1",
    "OPENADAPT_UPDATE_CHECK": "false",
    "OPENADAPT_EMAIL_SIGNUP": "false",
    "OPENADAPT_STORAGE_MODE": "air-gapped",
    "OPENADAPT_DEPLOYMENT_LANE": "byoc",
    "OPENADAPT_RUNNER_ENABLED": "false",
    "OPENADAPT_FLOW_REPORT_RUN": "0",
    "OPENADAPT_FLOW_HOSTED_WORKFLOW_ID": "",
    "OPENADAPT_CLOUD_EXECUTION_ID": "",
}


class RegulatedModeError(RuntimeError):
    """An operation cannot meet the local regulated policy."""


def _system_path(env: Mapping[str, str]) -> Path:
    if sys.platform == "win32":
        root = env.get("ProgramData") or env.get("PROGRAMDATA") or r"C:\ProgramData"
        return Path(root) / "OpenAdapt" / "regulated.json"
    return Path("/etc/openadapt/regulated.json")


def regulated_lock_path(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    return Path(env.get("OPENADAPT_REGULATED_LOCK_PATH") or _system_path(env))


def _locked(path: Path) -> bool:
    try:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(mode):
            raise ValueError
        # Inspect pairs so duplicate keys cannot turn a lock off.
        fields = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=tuple)
        if not isinstance(fields, tuple) or len(fields) != 1:
            raise ValueError
        ((name, value),) = fields
        if name != "regulated" or type(value) is not bool:
            raise ValueError
        return value
    except (OSError, ValueError, RecursionError):
        raise RegulatedModeError(
            "Cannot read the regulated mode lock. Ask IT to check its permissions "
            'and JSON format ({"regulated": true}). Nothing was run.'
        ) from None


def is_regulated_mode(
    argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None
) -> bool:
    env = os.environ if env is None else env
    args = list(sys.argv[1:] if argv is None else argv)
    if "--" in args:
        args = args[: args.index("--")]
    # An override can add a test lock, never hide an installed admin lock.
    installed = _system_path(env)
    selected = regulated_lock_path(env)
    locked = _locked(installed)
    if selected != installed:
        locked |= _locked(selected)
    enabled = env.get("OPENADAPT_REGULATED_MODE", "").strip().lower()
    return locked or "--regulated" in args or enabled in {"1", "true", "yes", "on"}
