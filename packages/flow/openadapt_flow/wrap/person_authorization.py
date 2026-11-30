"""Sign a teach authorization for ``wrap --person``, in the same terminal session.

An agent-taught program is admitted only when a person signed a teach
authorization for its task before the agent's first run
(:mod:`openadapt_flow.teach_authorization`). ``wrap --person`` already has that
person at an interactive terminal, so when no ``--teach-authorization`` is
given it offers to:

1. open (or, on a fresh key directory, create) the person's encrypted approver
   key;
2. start the signed approver roster with that person as its first approver,
   when the key directory has no roster yet. It never adds anyone to an
   existing roster: an approver already on it does that
   (``openadapt-flow jit approver add``);
3. write the statement for exactly this run (the task, the app's origin, the
   inputs' values, the constants the task shows and the one record it may
   write), show what it allows, and sign it once the person types ``yes``.

The result is the same :class:`~openadapt_flow.teach_authorization.TeachAuthority`
that ``--teach-authorization`` builds, so admission checks it the same way. The
passphrase comes from ``$OPENADAPT_JIT_KEY_PASSPHRASE`` or is asked for without
echo; it is never written anywhere.
"""

from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

__all__ = ["PersonAuthorizationError", "approver_id_for", "person_teach_authority"]

#: Where ``wrap`` keeps a person's approver key inside the key directory.
APPROVER_KEY_DIR = "approver-keys"
#: Where ``wrap`` writes the statements it signs inside the key directory.
STATEMENT_DIR = "teach-authorizations"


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


def _passphrase(
    env: Mapping[str, str],
    getpass_fn: Callable[[str], str],
    *,
    new: bool,
) -> str:
    from openadapt_flow.jit.authority import KEY_PASSPHRASE_ENV

    value = env.get(KEY_PASSPHRASE_ENV)
    if value:
        return value
    first = getpass_fn(
        "Choose a passphrase for your new approver key: "
        if new
        else "Passphrase for your approver key: "
    )
    if not first:
        raise PersonAuthorizationError(
            "approver_passphrase_missing", "an approver key needs a passphrase"
        )
    if new and getpass_fn("Type it again: ") != first:
        raise PersonAuthorizationError(
            "approver_passphrase_mismatch",
            "the two passphrases differ; nothing was created",
        )
    return first


def _spec(setup: Any, values: Mapping[str, str]) -> tuple[str, dict[str, Any]]:
    from openadapt_flow.teach_scope import origin_of

    common = setup.cache.common
    task_id = setup.cache.task_id(setup.instruction, values)
    summary = setup.instruction
    for name, value in values.items():
        summary = summary.replace("{" + name + "}", value)
    summary = " ".join(summary.split())[:500] or task_id
    spec = {
        "task": {"task_id": task_id, "summary": summary},
        "purposes": ["teach"],
        "origins": [str(origin_of(common["url"]))],
        "inputs": {str(k): {"value": str(v)} for k, v in values.items()},
        "constants": [
            {"value": str(c)}
            for c in dict.fromkeys(map(str, common.get("on_screen") or ()))
        ],
        "writes": {
            "record_kind": "record",
            "identity": {
                str(k): {"value": str(v)} for k, v in common["expect"].items()
            },
            "fields": {},
        },
    }
    return task_id, spec


def person_teach_authority(
    setup: Any,
    values: Mapping[str, str],
    *,
    person: str,
    key_dir: Optional[Path] = None,
    approver_root: Optional[str] = None,
    input_fn: Callable[[str], str] = input,
    getpass_fn: Optional[Callable[[str], str]] = None,
    out: Callable[[str], None] = print,
    env: Optional[Mapping[str, str]] = None,
) -> Any:
    """Have ``person`` sign a teach authorization for this run; return its authority.

    ``setup`` is the loaded task (:func:`~openadapt_flow.integrations.agents.recording.load_task`)
    and ``values`` this run's ``--param`` values. Every refusal raises
    :class:`PersonAuthorizationError` before anything is signed.
    """

    from openadapt_flow import teach_authorization as ta
    from openadapt_flow.approval_mode import approver_roster as roster
    from openadapt_flow.approval_mode.human_attestation import (
        AttestationRefused,
        load_signer,
    )
    from openadapt_flow.jit import authority, lifecycle

    if getpass_fn is None:
        import getpass

        getpass_fn = getpass.getpass
    env = dict(os.environ if env is None else env)
    key_dir = Path(key_dir) if key_dir else lifecycle.default_key_dir()
    approver = approver_id_for(person)
    key_path = key_dir / APPROVER_KEY_DIR / f"{approver}.pem"
    task_id, spec = _spec(setup, values)

    out("")
    out("An agent-taught program needs a teach authorization: a statement you sign,")
    out("before the agent's first run, saying what the agent may do. OpenAdapt will")
    out(f"write it for this run and you sign it with your approver key ({approver}).")

    try:
        entries = roster.load(key_dir).entries
    except roster.RosterError as exc:
        raise PersonAuthorizationError(exc.code, str(exc)) from exc
    if not entries:
        out(f"There is no approver list in {key_dir} yet.")
        reply = input_fn(
            f"Start one with you ({approver}) as its first approver? Type yes: "
        )
        if reply.strip().lower() != "yes":
            raise PersonAuthorizationError(
                "teach_auth_declined",
                "no approver list was started; nothing was signed",
            )
        new_key = not key_path.exists()
        passphrase = _passphrase(env, getpass_fn, new=new_key)
        key_env = {authority.KEY_PASSPHRASE_ENV: passphrase}
        try:
            if new_key:
                key_path.parent.mkdir(parents=True, exist_ok=True)
                authority.generate_encrypted_key(key_path, env=key_env)
            key = authority.load_encrypted_key(key_path, env=key_env)
            entry = roster.init_root(
                key_dir,
                principal=approver,
                public_key=authority.public_hex(key),
                sign=roster.file_key_signer(key),
            )
        except (authority.AuthorityError, roster.RosterError, OSError) as exc:
            raise PersonAuthorizationError(
                getattr(exc, "code", "approver_key_unusable"), str(exc)
            ) from exc
        root = approver_root or entry.public_key
        out(f"Started the approver list with {approver}; its root key is {root}.")
    else:
        root = (
            approver_root or env.get("OPENADAPT_APPROVER_ROOT") or entries[0].public_key
        )
        try:
            approvers = roster.verified_approvers(key_dir, root)
        except roster.RosterError as exc:
            raise PersonAuthorizationError(exc.code, str(exc)) from exc
        if approver not in approvers:
            raise PersonAuthorizationError(
                "teach_auth_unknown_signer",
                f"{approver} isn't on the approver list in {key_dir}. An approver on it "
                f"adds you (openadapt-flow jit approver add --principal {approver} "
                f"--public-key YOUR_KEY_HEX --signer-key THEIR_KEY.pem --approver-root "
                f"{root}), or pass --teach-authorization with a statement an approver signed",
            )
        if not key_path.exists():
            raise PersonAuthorizationError(
                "approver_key_missing",
                f"{approver} is on the approver list but there is no key at {key_path}",
            )
        passphrase = _passphrase(env, getpass_fn, new=False)
        key_env = {authority.KEY_PASSPHRASE_ENV: passphrase}

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    folder = key_dir / STATEMENT_DIR / f"{task_id.replace(':', '_')}-{stamp}"
    try:
        public_key = authority.public_hex(
            authority.load_encrypted_key(key_path, env=key_env)
        )
        signer = load_signer(
            key_path, key_dir, method="person_key", env=key_env, root=root
        )
        if signer.principal_id != approver:
            raise PersonAuthorizationError(
                "teach_auth_signer_mismatch",
                f"the key at {key_path} is {signer.principal_id} on the approver list, not {approver}",
            )
        statement = ta.create(
            folder,
            spec,
            authorizer=approver,
            authorizer_public_key=public_key,
        )
        preview = ta.verify(statement, key_dir=key_dir, root=root)
    except (
        AttestationRefused,
        ta.TeachAuthorizationError,
        authority.AuthorityError,
        OSError,
    ) as exc:
        raise PersonAuthorizationError(
            getattr(exc, "code", "teach_auth_unsigned"), str(exc)
        ) from exc
    if preview.statement is None:
        raise PersonAuthorizationError(str(preview.reason), preview.detail)
    out("")
    out(ta.render(preview))
    reply = input_fn("Sign this teach authorization? Type yes to sign: ")
    if reply.strip().lower() != "yes":
        raise PersonAuthorizationError(
            "teach_auth_declined", "not signed; the agent did not run"
        )
    try:
        ta.sign(statement, signer)
    except (ta.TeachAuthorizationError, AttestationRefused) as exc:
        raise PersonAuthorizationError(
            getattr(exc, "code", "teach_auth_unsigned"), str(exc)
        ) from exc
    result = ta.verify(statement, key_dir=key_dir, root=root)
    if not result.ok:
        raise PersonAuthorizationError(str(result.reason), result.detail)
    out(f"Signed. The statement is at {statement}.")
    return ta.TeachAuthority(statement, key_dir=key_dir, approver_root=root)


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()
