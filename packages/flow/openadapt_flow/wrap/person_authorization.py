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
3. write the statement for exactly this run (the task, the app's origins, the
   inputs by digest, the text the task declares and the one record it may
   write), show what it allows, and sign it once the person types ``yes``.

Without a pinned approver root (``--approver-root`` or
``OPENADAPT_APPROVER_ROOT``) only a roster rooted in the person's own key is
trusted, so a roster file another process wrote can't stand in for theirs. A
retry after a failed or rejected first run reuses the statement already kept
beside the task's draft while it still verifies.

The result is the same :class:`~openadapt_flow.teach_authorization.TeachAuthority`
that ``--teach-authorization`` builds, so admission checks it the same way. The
passphrase comes from ``$OPENADAPT_JIT_KEY_PASSPHRASE`` or is asked for without
echo; it is never written anywhere.
"""

from __future__ import annotations

import os
import re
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
    spec = {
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
    }
    try:
        ta.Task.model_validate(spec["task"])
        for bound in [*spec["inputs"].values(), *spec["constants"]]:
            ta.Bound.model_validate(bound)
        ta.Writes.model_validate(spec["writes"])
    except ValidationError as exc:
        raise PersonAuthorizationError(
            "teach_auth_malformed",
            "this task can't be written as a teach authorization: "
            + "; ".join(str(e.get("msg")) for e in exc.errors()[:3])
            + " (check the inputs, expect and on_screen values)",
        ) from exc
    return task_id, spec


def _decline(reply: str, message: str) -> None:
    if reply.strip().lower() != "yes":
        raise PersonAuthorizationError("teach_auth_declined", message)


def person_teach_authority(
    setup: Any,
    values: Mapping[str, str],
    *,
    person: str,
    key_dir: Optional[Path] = None,
    approver_root: Optional[str] = None,
    kept_dir: Optional[Path] = None,
    input_fn: Callable[[str], str] = input,
    getpass_fn: Optional[Callable[[str], str]] = None,
    out: Callable[[str], None] = print,
    env: Optional[Mapping[str, str]] = None,
) -> Any:
    """Have ``person`` sign a teach authorization for this run; return its authority.

    ``setup`` is the loaded task (:func:`~openadapt_flow.integrations.agents.recording.load_task`)
    and ``values`` this run's input values, secret ones included. ``kept_dir``
    is where the task's draft keeps its statement; one there that still
    verifies is reused. Every refusal raises :class:`PersonAuthorizationError`,
    and checks that can refuse run before a key or roster is created.
    """

    from pydantic import ValidationError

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
    try:
        pin = roster.pinned_root(approver_root, env=env)
        entries = roster.load(key_dir).entries
    except roster.RosterError as exc:
        raise PersonAuthorizationError(exc.code, str(exc)) from exc

    out("")
    out("An agent-taught program needs a teach authorization: a statement you sign,")
    out("before the agent's first run, saying what the agent may do. OpenAdapt will")
    out(f"write it for this run and you sign it with your approver key ({approver}).")

    def own_key(passphrase: str) -> Any:
        try:
            return authority.load_encrypted_key(
                key_path, env={authority.KEY_PASSPHRASE_ENV: passphrase}
            )
        except (authority.AuthorityError, OSError) as exc:
            raise PersonAuthorizationError(
                getattr(exc, "code", "approver_key_unusable"), str(exc)
            ) from exc

    if not entries:
        new_key = not key_path.exists()
        if pin is not None and new_key:
            raise PersonAuthorizationError(
                "approver_root_conflict",
                f"an approver root is pinned but {key_dir} has no approver list and "
                f"{approver} has no key there yet; unset the pin to start a list "
                "rooted in a new key, or use the key directory that pin belongs to",
            )
        out(f"There is no approver list in {key_dir} yet.")
        _decline(
            input_fn(
                f"Start one with you ({approver}) as its first approver? Type yes: "
            ),
            "no approver list was started; nothing was signed",
        )
        passphrase = _passphrase(env, getpass_fn, new=new_key)
        key_env = {authority.KEY_PASSPHRASE_ENV: passphrase}
        if not new_key:
            own = authority.public_hex(own_key(passphrase))
            if pin is not None and pin != own:
                raise PersonAuthorizationError(
                    "approver_root_conflict",
                    f"the pinned approver root isn't {approver}'s key, so a list "
                    "started here would not be trusted; nothing was created",
                )
        try:
            if new_key:
                key_path.parent.mkdir(parents=True, exist_ok=True)
                authority.generate_encrypted_key(key_path, env=key_env)
            key = own_key(passphrase)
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
        root = entry.public_key
        out(f"Started the approver list with {approver}; its root key is {root}.")
    else:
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
        passphrase = _passphrase(env, getpass_fn, new=False)
        key_env = {authority.KEY_PASSPHRASE_ENV: passphrase}
        own = authority.public_hex(own_key(passphrase))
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

    if kept_dir is not None and (Path(kept_dir) / ta.STATEMENT_FILE).exists():
        kept = ta.TeachAuthority(
            Path(kept_dir) / ta.STATEMENT_FILE, key_dir=key_dir, approver_root=root
        )
        try:
            check = kept.verify(purpose="teach", task_id=task_id)
            if check.statement is None:
                raise ta.TeachAuthorizationError("teach_auth_malformed")
            # It must also allow this run's input values (bound by digest).
            ta.resolve_inputs(check.statement, values)
        except ta.TeachAuthorizationError as exc:
            raise PersonAuthorizationError(
                "teach_auth_pending_draft",
                f"{kept_dir} holds a teach authorization from an earlier attempt that "
                f"doesn't cover this run ({exc.code}): it expired or names other input "
                f"values. That draft can't be admitted with these values; rerun with "
                f"the same values, or remove {Path(kept_dir).parent} to teach this "
                "task again",
            ) from exc
        out(
            f"Using the teach authorization already kept for this task ({kept.statement})."
        )
        return kept

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    folder = key_dir / STATEMENT_DIR / f"{task_id.replace(':', '_')}-{stamp}"
    try:
        signer = load_signer(
            key_path, key_dir, method="person_key", env=key_env, root=root
        )
        if signer.principal_id != approver:
            raise PersonAuthorizationError(
                "teach_auth_signer_mismatch",
                f"the key at {key_path} is {signer.principal_id} on the approver list, not {approver}",
            )
        folder.mkdir(parents=True, mode=0o700)
        statement = ta.create(
            folder,
            spec,
            authorizer=approver,
            authorizer_public_key=authority.public_hex(own_key(passphrase)),
        )
        preview = ta.verify(statement, key_dir=key_dir, root=root)
    except ValidationError as exc:
        raise PersonAuthorizationError("teach_auth_malformed", str(exc)) from exc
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
    _decline(
        input_fn("Sign this teach authorization? Type yes to sign: "),
        "not signed; the agent did not run",
    )
    signed = ta.TeachAuthority(statement, key_dir=key_dir, approver_root=root)
    try:
        ta.sign(statement, signer)
        # The same check admission runs, pins included.
        signed.verify(purpose="teach", task_id=task_id)
    except (ta.TeachAuthorizationError, AttestationRefused) as exc:
        raise PersonAuthorizationError(
            getattr(exc, "code", "teach_auth_unsigned"), str(exc)
        ) from exc
    out(f"Signed. The statement is at {statement}.")
    return signed
