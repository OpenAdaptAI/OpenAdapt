"""The one consent ``wrap --person`` asks before the agent's first run.

An agent-taught program is admitted only when a person signed a teach
authorization for its task before the agent's first run
(:mod:`openadapt_flow.teach_authorization`). ``wrap --person`` has that person
at a terminal, so instead of a separate signing step it asks one question,
"may the agent do this, once, within these limits?", and on ``y`` it:

1. on a fresh key directory, creates the person's approver key and starts the
   signed approver roster with them as its first approver. It never adds
   anyone to an existing roster: an approver already on it does that
   (``openadapt-flow jit approver add``);
2. writes the statement for exactly this run (the task, the app's origins,
   the inputs by digest, the text the task declares, the one record it may
   write and the actions it may never take) and signs it with that key.

The key is encrypted under ``$OPENADAPT_JIT_KEY_PASSPHRASE`` when it is set,
else under a passphrase derived from this computer's local at-rest key
(:func:`openadapt_flow.at_rest.local_key`), so a solo user is never asked for
one. That key is a file only this user can read, the same protection the
local admission key has: anything running as this user could sign with it.
Teams keep a shared roster under a pinned root and set the passphrase.

Without a pinned approver root (``--approver-root`` or
``OPENADAPT_APPROVER_ROOT``) only a roster rooted in the person's own key is
trusted, so a roster file another process wrote can't stand in for theirs. A
retry after a failed or rejected first run reuses the statement already kept
beside the task's draft while it still covers the run, and asks nothing.

The result is the same :class:`~openadapt_flow.teach_authorization.TeachAuthority`
that ``--teach-authorization`` builds, so admission checks it the same way.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

__all__ = ["PersonAuthorizationError", "approver_id_for", "person_teach_authority"]

#: Where ``wrap`` keeps a person's approver key inside the key directory.
APPROVER_KEY_DIR = "approver-keys"
#: Where ``wrap`` writes the statements it signs inside the key directory.
STATEMENT_DIR = "teach-authorizations"

#: Actions the statement forbids, none of which typing values and saving one
#: record should need. ``delete_request`` refuses every HTTP DELETE to the
#: app before it is sent, so the first save the gate allows is not a delete
#: on the consented record. A delete sent another way (a POST, a method
#: override header) is left to the read-back, and an app whose save also
#: sends a DELETE of its own (releasing an edit lock) is refused, failing
#: closed. Drag and new windows stay allowed: an app may open its editor in a
#: window, or need a drag to reach a field.
FORBIDDEN_ACTIONS = (
    "paste",
    "right_click",
    "download",
    "file_upload",
    "delete_request",
)

#: How the consent names each forbidden action.
_FORBIDDEN_WORDS = {
    "paste": "paste",
    "right_click": "right-click",
    "download": "download files",
    "file_upload": "upload files",
    "delete_request": "send a delete request",
}


class PersonAuthorizationError(RuntimeError):
    """The teach authorization could not be signed here; ``message`` says what to do."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{message} [{code}]")
        self.code = code
        self.message = message


def approver_id_for(person: str) -> str:
    """The approver id for a person's name: ``Richard Abrich`` -> ``richard.abrich``.

    Approver ids allow letters, digits and ``. _ : @ -``, and start with a
    letter or digit. Raises when nothing usable is left.
    """

    slug = re.sub(r"[^a-z0-9._:@-]+", ".", person.strip().lower()).strip(".-_:@")
    slug = re.sub(r"\.{2,}", ".", slug)[:128]
    if not slug or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$", slug):
        raise PersonAuthorizationError(
            "approver_id_invalid",
            f"can't make an approver id from {person!r}; use a name with letters or digits",
        )
    return slug


def _key_passphrase(env: Mapping[str, str], approver: str) -> str:
    """The approver key's passphrase: the environment's, else one derived
    from this computer's local at-rest key (never written anywhere)."""

    from openadapt_flow.jit.authority import KEY_PASSPHRASE_ENV

    given = env.get(KEY_PASSPHRASE_ENV)
    if given:
        return given
    from openadapt_flow import at_rest

    try:
        local = at_rest.local_key()
    except at_rest.LocalKeyError as exc:
        raise PersonAuthorizationError("approver_key_unusable", str(exc)) from exc
    return hmac.new(
        local.encode("utf-8"),
        b"openadapt-approver-key/v1:" + approver.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _spec(setup: Any, values: Mapping[str, str]) -> tuple[str, dict[str, Any]]:
    """The statement for this run, checked before anything is created.

    Inputs are bound by digest: a sign-in value (from ``--param`` or
    ``OPENADAPT_FLOW_SECRET_<NAME>``) is never written into the statement,
    which is copied beside the draft. The person passed those values on this
    command line, so the digest hides nothing from them.
    """

    from pydantic import ValidationError

    from openadapt_flow import teach_authorization as ta
    from openadapt_flow.teach_scope import origin_of

    common = setup.cache.common
    task_id = setup.cache.task_id(setup.instruction, values)
    # The instruction with its {placeholders}, so no input value is spelled out.
    summary = " ".join(str(setup.instruction).split())[:500] or task_id
    origins = [str(origin_of(common["url"]))]
    for extra in common.get("allow_origins") or ():
        origin = str(origin_of(str(extra)))
        if origin not in origins:
            origins.append(origin)
    texts = [
        *map(str, common.get("on_screen") or ()),
        *map(str, common.get("constants") or ()),
    ]
    spec: dict[str, Any] = {
        "task": {"task_id": task_id, "summary": summary},
        # Repair re-checks the admitted program's authorization for "repair".
        "purposes": ["teach", "repair"],
        "origins": origins,
        "inputs": {
            str(k): {"sha256": ta.value_sha256(str(v))} for k, v in values.items()
        },
        "constants": [{"value": t} for t in dict.fromkeys(texts)],
        "writes": {
            "record_kind": "record",
            "identity": {
                str(k): {"value": str(v)} for k, v in common["expect"].items()
            },
            "fields": {},
        },
        "forbidden": {"actions": list(FORBIDDEN_ACTIONS)},
    }
    try:
        ta.Task.model_validate(spec["task"])
        for bound in [*spec["inputs"].values(), *spec["constants"]]:
            ta.Bound.model_validate(bound)
        ta.Writes.model_validate(spec["writes"])
        ta.Forbidden.model_validate(spec["forbidden"])
    except ValidationError as exc:
        raise PersonAuthorizationError(
            "teach_auth_malformed",
            "this task can't be written as a teach authorization: "
            + "; ".join(str(e.get("msg")) for e in exc.errors()[:3])
            + " (check the inputs, expect and on_screen values)",
        ) from exc
    return task_id, spec


def _consent_text(spec: Mapping[str, Any], names: Sequence[str]) -> list[str]:
    """What the person agrees to, in plain words.

    ``names`` are the task's declared input names, never the run's values:
    a sign-in value must not reach the terminal or a log.
    """

    identity = ", ".join(
        f"{name} = {bound['value']}"
        for name, bound in spec["writes"]["identity"].items()
    )
    lines = [
        "",
        "The agent will do this task once, so OpenAdapt can learn it:",
        f"  {spec['task']['summary']}",
        "It may only:",
        f"  open  {', '.join(spec['origins'])}",
    ]
    if names:
        lines.append(f"  type  the values you passed for {', '.join(names)}")
    constants = [c["value"] for c in spec["constants"]]
    if constants:
        lines.append(f"  type  {', '.join(repr(c) for c in constants)}")
    lines.append(f"  save  one record where {identity}")
    forbidden = [_FORBIDDEN_WORDS[a] for a in spec["forbidden"]["actions"]]
    if forbidden:
        listed = ", ".join(forbidden[:-1])
        listed = f"{listed} or {forbidden[-1]}" if listed else forbidden[0]
        lines.append(f"It may never {listed}.")
    return lines


def person_teach_authority(
    setup: Any,
    values: Mapping[str, str],
    *,
    person: str,
    key_dir: Optional[Path] = None,
    approver_root: Optional[str] = None,
    kept_dir: Optional[Path] = None,
    input_fn: Callable[[str], str] = input,
    out: Callable[[str], None] = print,
    env: Optional[Mapping[str, str]] = None,
) -> Any:
    """Ask ``person`` once to let the agent do this run; return its signed authority.

    ``setup`` is the loaded task (:func:`~openadapt_flow.integrations.agents.recording.load_task`)
    and ``values`` this run's input values, secret ones included. ``kept_dir``
    is where the task's draft keeps its statement; one there that still
    covers this run is reused without asking. Every refusal raises
    :class:`PersonAuthorizationError`, and nothing is created before the
    person says yes.
    """

    from pydantic import ValidationError

    from openadapt_flow import teach_authorization as ta
    from openadapt_flow.approval_mode import approver_roster as roster
    from openadapt_flow.approval_mode.human_attestation import (
        AttestationRefused,
        load_signer,
    )
    from openadapt_flow.jit import authority, lifecycle

    env = dict(os.environ if env is None else env)
    key_dir = Path(key_dir) if key_dir else lifecycle.default_key_dir()
    approver = approver_id_for(person)
    key_path = key_dir / APPROVER_KEY_DIR / f"{approver}.pem"
    task_id, spec = _spec(setup, values)
    try:
        pin = roster.pinned_root(approver_root, env=env)
        entries = roster.load(key_dir).entries
    except roster.RosterError as exc:
        raise PersonAuthorizationError(exc.code, str(exc)) from exc
    key_env = {authority.KEY_PASSPHRASE_ENV: _key_passphrase(env, approver)}

    def own_public() -> str:
        try:
            return authority.public_hex(
                authority.load_encrypted_key(key_path, env=key_env)
            )
        except (authority.AuthorityError, OSError) as exc:
            raise PersonAuthorizationError(
                getattr(exc, "code", "approver_key_unusable"), str(exc)
            ) from exc

    kept = Path(kept_dir) / ta.STATEMENT_FILE if kept_dir is not None else None
    stale = (
        f"{kept_dir} holds a teach authorization from an earlier attempt that "
        "doesn't cover this run: it expired, or names other input values or "
        "another approver list. That draft can't be admitted with these values; "
        f"rerun with the same values, or remove {Path(kept_dir or '.').parent} to "
        "teach this task again"
    )

    if entries:
        if not key_path.exists():
            raise PersonAuthorizationError(
                "teach_auth_unknown_signer",
                f"{approver} has no approver key in {key_dir}, which already has an "
                f"approver list. Make one (openadapt-flow jit keygen --out {key_path}) "
                f"and ask an approver on the list to add you (openadapt-flow jit "
                f"approver add --principal {approver} --public-key YOUR_KEY_HEX "
                "--signer-key THEIR_KEY.pem --approver-root ROOT), or pass "
                "--teach-authorization with a statement an approver signed",
            )
        own = own_public()
        # Unpinned, only a list rooted in this person's own key is trusted: a
        # list another process wrote could otherwise name itself the root.
        root = pin or own
        try:
            approvers = roster.verified_approvers(key_dir, root)
        except roster.RosterError as exc:
            hint = (
                ""
                if pin
                else " It isn't rooted in your key; if you trust it, pin its root "
                "with --approver-root or OPENADAPT_APPROVER_ROOT."
            )
            raise PersonAuthorizationError(exc.code, f"{exc}.{hint}") from exc
        if approvers.get(approver) != own:
            raise PersonAuthorizationError(
                "teach_auth_unknown_signer",
                f"{approver} isn't on the approver list in {key_dir} with this key. An "
                f"approver on it adds you (openadapt-flow jit approver add --principal "
                f"{approver} --public-key {own} --signer-key THEIR_KEY.pem "
                f"--approver-root {root}), or pass --teach-authorization with a "
                "statement an approver signed",
            )
        if kept is not None and kept.exists():
            reused = ta.TeachAuthority(kept, key_dir=key_dir, approver_root=root)
            try:
                check = reused.verify(purpose="teach", task_id=task_id)
                if check.statement is None:
                    raise ta.TeachAuthorizationError("teach_auth_malformed")
                # It must also allow this run's input values (bound by digest).
                ta.resolve_inputs(check.statement, values)
            except ta.TeachAuthorizationError as exc:
                raise PersonAuthorizationError(
                    "teach_auth_pending_draft", f"{stale} ({exc.code})"
                ) from exc
            # A statement signed before an action joined the forbidden list
            # allows that action now: it no longer covers this run.
            missing = set(spec["forbidden"]["actions"]) - set(
                check.statement.forbidden.actions
            )
            if missing:
                raise PersonAuthorizationError(
                    "teach_auth_pending_draft",
                    f"{kept_dir} holds a teach authorization from an earlier "
                    "attempt that doesn't forbid everything this run must "
                    f"forbid ({', '.join(sorted(missing))}). Remove "
                    f"{Path(kept_dir or '.').parent} to teach this task again",
                )
            out(f"Using the permission you gave for this task earlier ({kept}).")
            return reused
    else:
        if kept is not None and kept.exists():
            # Signed under an approver list that is gone: it can't verify.
            raise PersonAuthorizationError("teach_auth_pending_draft", stale)
        if pin is not None and (not key_path.exists() or own_public() != pin):
            raise PersonAuthorizationError(
                "approver_root_conflict",
                f"an approver root is pinned, but {key_dir} has no approver list and "
                f"{approver}'s key there isn't that root; unset the pin to start a "
                "list rooted in your key, or use the key directory the pin belongs "
                "to. Nothing was created",
            )

    # Names come from the task, not from ``values``, which holds secrets.
    names = [str(name) for name in setup.parameters if name in values]
    for line in _consent_text(spec, names):
        out(line)
    reply = input_fn("Allow it? [y/N] ").strip().lower()
    if reply not in ("y", "yes"):
        raise PersonAuthorizationError(
            "teach_auth_declined", "not allowed; the agent did not run"
        )

    try:
        if not entries:
            if not key_path.exists():
                key_path.parent.mkdir(parents=True, exist_ok=True)
                authority.generate_encrypted_key(key_path, env=key_env)
            key = authority.load_encrypted_key(key_path, env=key_env)
            root = roster.init_root(
                key_dir,
                principal=approver,
                public_key=authority.public_hex(key),
                sign=roster.file_key_signer(key),
            ).public_key
        signer = load_signer(
            key_path, key_dir, method="person_key", env=key_env, root=root
        )
        if signer.principal_id != approver:
            raise PersonAuthorizationError(
                "teach_auth_signer_mismatch",
                f"the key at {key_path} is {signer.principal_id} on the approver "
                f"list, not {approver}",
            )
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        folder = key_dir / STATEMENT_DIR / f"{task_id.replace(':', '_')}-{stamp}"
        folder.mkdir(parents=True, mode=0o700)
        statement = ta.create(
            folder, spec, authorizer=approver, authorizer_public_key=own_public()
        )
        ta.sign(statement, signer)
        signed = ta.TeachAuthority(statement, key_dir=key_dir, approver_root=root)
        # The same check admission runs, pins included.
        signed.verify(purpose="teach", task_id=task_id)
    except ValidationError as exc:
        raise PersonAuthorizationError("teach_auth_malformed", str(exc)) from exc
    except (
        AttestationRefused,
        ta.TeachAuthorizationError,
        authority.AuthorityError,
        roster.RosterError,
        OSError,
    ) as exc:
        raise PersonAuthorizationError(
            getattr(exc, "code", "teach_auth_unsigned"), str(exc)
        ) from exc
    out(f"Recorded your permission, signed as {approver} ({statement}).")
    return signed
