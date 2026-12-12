"""At-most-once local runs: the deployment's idempotency key in a local ledger.

With ``idempotency.key_env`` set in the deployment config, ``openadapt-flow
run`` and ``replay`` reserve that key in an
:class:`~openadapt_flow.transaction.IdempotencyLedger` before any input. A
later run with the same key -- for example a fresh run started after the first
was killed right after its save, instead of a durable resume -- is refused
before it acts, so it can't repeat the save (#2810). A durable resume keeps the
first run's identity and is not refused here; its own checkpoints stop it from
delivering again.

Without ``key_env`` nothing changes. Managed runs keep the hosted runner's own
ledger, and qualification cases each have their own run identity, so neither
uses this one. A worklist pool runs one item per run and would refuse every item
after the first under one key, so the pair is refused.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

#: Ledger namespace for local CLI runs (the agent server and the hosted
#: runner keep their own namespaces in their own ledgers).
LEDGER_NAMESPACE = "openadapt-flow-local/v1"


class LocalIdempotencyError(ValueError):
    """The deployment names an idempotency key this run can't use."""


def default_ledger_path() -> Path:
    """``$OPENADAPT_HOME/flow/idempotency.sqlite`` (``~/.openadapt`` by default)."""

    home = Path(os.environ.get("OPENADAPT_HOME", Path.home() / ".openadapt"))
    return home / "flow" / "idempotency.sqlite"


@dataclass(frozen=True)
class LocalIdempotency:
    """The ledger and the key one local run reserves in it."""

    ledger: Any
    key: str

    def arm(self, replayer: Any) -> dict[str, str]:
        """Give ``replayer`` the ledger; returns the ``run`` keyword for the key."""

        replayer.idempotency_ledger = self.ledger
        return {"idempotency_key": self.key}


def local_idempotency(section: Any) -> Optional[LocalIdempotency]:
    """Build the ledger and read the key from a deployment ``idempotency`` section.

    Returns None when ``key_env`` is not set. Raises
    :class:`LocalIdempotencyError` when it names an unset or empty variable.
    """

    name = getattr(section, "key_env", None)
    if not name:
        return None
    key = os.environ.get(name, "").strip()
    if not key:
        raise LocalIdempotencyError(
            f"idempotency.key_env names {name!r}, which is not set; set it to "
            "this operation's key, or remove idempotency.key_env"
        )
    from openadapt_flow.transaction import IdempotencyLedger

    configured = getattr(section, "ledger_path", None)
    path = Path(configured).expanduser() if configured else default_ledger_path()
    return LocalIdempotency(IdempotencyLedger(path, namespace=LEDGER_NAMESPACE), key)


def bind_local_idempotency(
    args: Any, cfg: Any, qualification_case: Optional[Any]
) -> None:
    """Set ``args._local_idempotency`` for this run before anything runs.

    Raises SystemExit (nothing executed) when the key can't be used.
    """

    args._local_idempotency = None
    section = getattr(cfg, "idempotency", None)
    if not getattr(section, "key_env", None) or qualification_case is not None:
        return
    if getattr(args, "_delivery_authority_kind", "customer_local") != "customer_local":
        return
    from openadapt_flow.cli_worklist_pool import requested_pool

    if requested_pool(args, cfg) is not None:
        raise SystemExit(
            "run REFUSED: idempotency.key_env names one key for the whole run, "
            "and a worklist pool runs each item as its own run. Nothing was "
            "executed."
        )
    try:
        args._local_idempotency = local_idempotency(section)
    except (ValueError, RuntimeError, OSError) as exc:
        raise SystemExit(f"run REFUSED: {exc}. Nothing was executed.") from exc
