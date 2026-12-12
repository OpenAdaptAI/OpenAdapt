"""Signing, issuer role bindings and the role records beside a key.

Part of :mod:`openadapt_flow.execute.keys`, which re-exports every name here."""

from __future__ import annotations

import errno
import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path, PurePath
from typing import TypeVar

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from openadapt_flow.execute import _key_files, _key_lock
from openadapt_flow.execute._key_files import (
    _KEY_NAME,
    _ROLE_NAME,
    _lexists_at,
)
from openadapt_flow.execute._key_lock import (
    _publish_exclusive_at,
)


def fingerprint_of(public_key: Ed25519PublicKey) -> str:
    raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _read_issuer_at(fd: int, data_dir: Path, fingerprint: str) -> bytes | None:
    """``issuers/<fingerprint>.json`` read through the open directory ``fd``
    (``data_dir``); ``None`` only when nothing is there. An ``issuers`` that
    is no directory or a symlink to nothing, or a record that is a symlink
    or cannot be read, raises ``ValueError``."""
    path = _issuer_path(data_dir, fingerprint)
    try:
        issuers = _key_files._open_dir(ISSUERS_DIR, dir_fd=fd)
    except FileNotFoundError:
        if _lexists_at(ISSUERS_DIR, fd):
            raise ValueError(f"{path.parent} is a symlink to nothing") from None
        return None
    except OSError as exc:
        raise ValueError(f"{path.parent} cannot be read ({exc})") from exc
    try:
        return _key_files._read_regular_bytes(path.name, dir_fd=issuers)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"issuer record {path} cannot be read ({exc})") from exc
    finally:
        os.close(issuers)


def sign_bytes(key: Ed25519PrivateKey, payload: bytes) -> str:
    return "ed25519:" + key.sign(payload).hex()


def verify_signature(
    public_key: Ed25519PublicKey, payload: bytes, signature: str
) -> bool:
    if not signature.startswith("ed25519:"):
        return False
    try:
        public_key.verify(bytes.fromhex(signature.split(":", 1)[1]), payload)
    except (ValueError, TypeError, InvalidSignature):
        return False
    return True


#: What a role binding signs, beside the receipt itself: which role the key
#: had when it signed this receipt. Domain-separated from every receipt.
ROLE_BINDING_SCHEMA = "openadapt.issuer-role-binding/v1"
#: Public halves of every key a worker has signed with, by fingerprint, each
#: with its role (demo or not), so a receipt still verifies, and keeps its
#: label, after its key is replaced. Outside every key directory, so
#: replacing a key leaves it in place.
ISSUERS_DIR = "issuers"


def _role_binding(
    *,
    demo: bool,
    issuer_key_fingerprint: str,
    receipt_id: str,
    execution_id: str | None,
) -> bytes:
    binding: dict[str, object] = {
        "demo": bool(demo),
        "issuer_key_fingerprint": issuer_key_fingerprint,
        "receipt_id": receipt_id,
        "schema": ROLE_BINDING_SCHEMA,
    }
    if execution_id is not None:
        binding["execution_id"] = execution_id
    return json.dumps(
        binding, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def sign_role_binding(
    key: Ed25519PrivateKey,
    *,
    demo: bool,
    receipt_id: str,
    execution_id: str | None = None,
) -> str:
    """Sign, with the key that signs the receipt, that it signed
    ``receipt_id`` (for ``execution_id``, where there is one) as a demo key
    or not. The receipt's own signature stays over the receipt alone."""
    return sign_bytes(
        key,
        _role_binding(
            demo=demo,
            issuer_key_fingerprint=fingerprint_of(key.public_key()),
            receipt_id=receipt_id,
            execution_id=execution_id,
        ),
    )


def verify_role_binding(
    public_key: Ed25519PublicKey,
    signature: object,
    *,
    demo: bool,
    receipt_id: object,
    execution_id: str | None = None,
) -> bool:
    """Whether ``signature`` binds exactly this role, issuer and receipt."""
    if not isinstance(signature, str) or not isinstance(receipt_id, str):
        return False
    return verify_signature(
        public_key,
        _role_binding(
            demo=demo,
            issuer_key_fingerprint=fingerprint_of(public_key),
            receipt_id=receipt_id,
            execution_id=execution_id,
        ),
        signature,
    )


def _issuer_path(data_dir: Path, fingerprint: str) -> Path:
    return data_dir / ISSUERS_DIR / f"{fingerprint.split(':', 1)[-1]}.json"


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for name, value in pairs:
        if name in out:
            raise ValueError(f"duplicate key {name!r}")
        out[name] = value
    return out


def _reject_json_constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


def _read_record(path: Path, data: bytes | None = None) -> object:
    """``path`` (or ``data``, already read from it) parsed as JSON, refusing
    a repeated key, whose meaning depends on the parser, and ``NaN`` or
    ``Infinity``, which are not JSON. ``FileNotFoundError`` only when
    nothing is there: a symlink to nothing, at ``path`` or a directory above
    it, is a record that cannot be read (``ValueError``), never an absent
    one."""
    if data is None:
        data = _read_record_bytes(path)
    return json.loads(
        data.decode("ascii"),
        object_pairs_hook=_no_duplicate_keys,
        parse_constant=_reject_json_constant,
    )


def _read_record_bytes(path: Path) -> bytes:
    """The bytes of the record at ``path``; ``FileNotFoundError`` only when
    nothing is there, never for a symlink to nothing at ``path`` or above."""
    try:
        return _key_files._read_regular_bytes(path)
    except FileNotFoundError:
        for name in (path, *path.parents):
            if os.path.islink(name) and not os.path.exists(name):
                raise ValueError(f"{name} is a symlink to nothing") from None
        raise


_P = TypeVar("_P", bound=PurePath)


def _logical_path(
    raw: _P,
    *,
    cwd: _P | None = None,
    drive_cwd: Callable[[str], str] = os.path.abspath,
) -> _P:
    """``raw`` made absolute the way the OS walks it, with its symlinks
    kept. A ``..`` steps out of the directory reached so far: a symlink's
    target's parent (so ``link/..`` is resolved, as the OS walks it), an
    ordinary directory's parent as written (so ``alias/sub/..`` keeps
    ``alias``). Every other component stays as written, so
    ``sub/../alias/key.pem`` keeps ``alias`` and the archive beside it. A
    ``..`` out of a name that is missing, no directory, or not searchable
    raises ``FileNotFoundError``, ``NotADirectoryError`` or
    ``PermissionError``, as the OS refuses to walk it; the last component
    need not exist. A Windows path keeps its anchor: ``\\vault`` is on the
    current (``cwd``) drive, and ``D:item`` is relative to drive ``D:``'s
    own current directory (``drive_cwd``)."""
    cur = _walk_start(raw, cwd, drive_cwd)
    for part in raw.parts[1:] if raw.anchor else raw.parts:
        if part == ".":
            continue
        if part == "..":
            here = Path(cur)
            os.stat(here / "..")  # as the OS walks it: exists, a dir, searchable
            if here.is_symlink():
                cur = type(raw)(here.resolve(strict=True).parent)
            else:
                cur = cur.parent
        else:
            cur = cur / part
    return cur


def _walk_start(raw: _P, cwd: _P | None, drive_cwd: Callable[[str], str]) -> _P:
    """Where the OS starts walking ``raw``: its anchor, the current drive's
    root for a rooted path with no drive, a drive's current directory for a
    drive-relative path, or the current directory."""
    cls = type(raw)

    def here() -> _P:
        return cls(os.getcwd()) if cwd is None else cwd

    if raw.is_absolute():
        return cls(raw.anchor)
    if raw.root:  # \vault: rooted on the current drive
        return cls(here().drive + raw.root)
    if raw.drive:  # D:item: relative to that drive's current directory
        current = here()
        if raw.drive.casefold() == current.drive.casefold():
            return current
        return cls(drive_cwd(raw.drive))
    return here()


def _spellings(path: Path) -> tuple[Path, ...]:
    """``path`` as written, made absolute with its symlinks kept
    (:func:`_logical_path`), and resolved: a directory reached through a
    symlink has an archive beside it under each spelling."""
    logical = _logical_path(Path(path))
    return tuple(dict.fromkeys((logical, logical.resolve())))


def _role_names(
    pem_name: str, key: Ed25519PrivateKey | Ed25519PublicKey
) -> tuple[str, ...]:
    """The role records read for ``key`` in the key file ``pem_name``: its
    directory's, its own (:func:`role_record_name`), and those earlier
    versions named for the key file: ``<pem_name>.role.json`` (where that
    name fits) and a hash of the key file's name."""
    if pem_name == _KEY_NAME:
        legacy: tuple[str, ...] = ()
    else:
        raw = pem_name.encode("utf-8", "surrogateescape")
        hashed = f"pem-{hashlib.sha256(raw).hexdigest()[:32]}.role.json"
        named = (f"{pem_name}.role.json",) if len(raw) + 10 <= 255 else ()
        legacy = (*named, hashed)
    return tuple(dict.fromkeys((_ROLE_NAME, _key_record_name(key), *legacy)))


def _check_role_records(
    public: Ed25519PublicKey,
    directory: Path,
    pem_name: str,
    *,
    demo: bool,
    dir_fd: int | None = None,
    search_only: bool = False,
) -> None:
    """Refuse ``public`` for this role by the role records in ``directory``
    (read by name in ``dir_fd``, where given). Those :func:`_role_names`
    names for the key file ``pem_name``, and for each name the directory
    lists for that same file (another case of it), are checked as
    :func:`check_role_slot` checks them. Every other record there was named
    for some key file by an earlier version, whatever that file is called
    now: one that reads cleanly and records this key with the other role
    is refused too; one that cannot be read may be any other file's, and
    is left to it, whatever the case of its ``.role.json``. A directory
    that is absent, or may be searched but not listed (``search_only``,
    for ``dir_fd``), is read by name; one that fails to list for any other
    reason is refused."""
    entries = _list_records(directory, dir_fd, search_only=search_only)
    names = list(_role_names(pem_name, public))
    if pem_name != _KEY_NAME:
        folded = pem_name.casefold()
        for entry in entries:
            if entry != pem_name and entry.casefold() == folded:
                if _same_file(directory, entry, pem_name, dir_fd):
                    names.extend(_role_names(entry, public))
    names = list(dict.fromkeys(names))
    for name in names:
        where = directory / name
        data = _role_bytes(where, dir_fd)
        if data is not None:
            check_role_slot(public, where, demo=demo, data=data)
    public_raw = _public_raw(public)
    for entry in entries:
        if not entry.lower().endswith(".role.json") or entry in names:
            continue
        where = directory / entry
        try:
            data = _role_bytes(where, dir_fd)
            recorded = None if data is None else _read_role_record(where, data)
        except ValueError:
            continue
        if recorded is not None and recorded[0] == public_raw:
            _check_role_record(where, public_raw, demo=demo, data=data)


def _list_records(
    directory: Path, dir_fd: int | None, *, search_only: bool = False
) -> list[str]:
    """The names in ``directory`` (the open directory ``dir_fd``, where
    given); none where it is not there or may be searched but not listed
    (``dir_fd`` opened ``search_only``, or by path a directory that denies
    listing, read by path because it could not be opened), whose records
    are then read by name. Any other failure raises ``ValueError``: a
    listing that fails never hides a record, and a descriptor opened for
    listing that is then denied (``EACCES``) is such a failure."""
    if dir_fd is not None and search_only:
        return []  # opened search-only: nothing to list
    try:
        return os.listdir(directory if dir_fd is None else dir_fd)
    except OSError as exc:
        # Matched by errno: EPERM (a PermissionError too) and ENOTDIR are
        # failures, never an empty directory; so is any denial on a
        # descriptor that was opened to be listed.
        if dir_fd is None and exc.errno in (errno.ENOENT, errno.EACCES):
            return []
        raise ValueError(f"{directory} cannot be listed ({exc})") from exc


def _same_file(directory: Path, one: str, other: str, dir_fd: int | None) -> bool:
    """Whether the names ``one`` and ``other`` in ``directory`` (or the open
    directory ``dir_fd``) are one file."""
    try:
        if dir_fd is None:
            return os.path.samefile(directory / one, directory / other)
        return os.path.samestat(
            os.stat(one, dir_fd=dir_fd), os.stat(other, dir_fd=dir_fd)
        )
    except OSError:
        return False


def role_record_name(pem_name: str, key: Ed25519PrivateKey | Ed25519PublicKey) -> str:
    """The role record bound for ``key`` in the key file ``pem_name``:
    ``ed25519.pem`` keeps ``ed25519.role.json``; any other key file has one
    named by its public key, so every spelling of one file (another case, a
    hard link, another name) binds one record, two keys side by side never
    share one, and the name always fits."""
    return _ROLE_NAME if pem_name == _KEY_NAME else _key_record_name(key)


def _key_record_name(key: Ed25519PrivateKey | Ed25519PublicKey) -> str:
    digest = hashlib.sha256(_public_raw(key)).hexdigest()
    return f"key-{digest[:32]}.role.json"


def _role_bytes(path: Path, dir_fd: int | None = None) -> bytes | None:
    """The role record at ``path`` (read by name through the open directory
    ``dir_fd``, where given); ``None`` only when nothing is there. One that
    cannot be read raises ``ValueError``."""
    try:
        if dir_fd is None:
            return _read_record_bytes(path)
        return _key_files._read_regular_bytes(path.name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"key role record {path} cannot be read ({exc})") from exc


def _publish_role_record(
    path: Path,
    key: Ed25519PrivateKey | Ed25519PublicKey,
    *,
    demo: bool,
    dir_fd: int | None = None,
    created: list[tuple[Path, int | None]] | None = None,
) -> bool:
    """Publish ``key``'s public half and role at ``path`` by exclusive
    create, never replacing it; with ``dir_fd``, by name in that open
    directory, however ``path`` is renamed meanwhile. A record already there
    must name this key with this role, and then nothing is written; one that
    names another, or cannot be read, is refused and left in place. True
    only when this call created the record, which is added to ``created``
    the moment it exists, so an error after that still removes it."""
    public_raw = _public_raw(key)
    current = _role_bytes(path, dir_fd)
    if current is not None:
        _check_role_record(path, public_raw, demo=demo, data=current)
        return False
    record = {"public_key_hex": public_raw.hex(), "demo": bool(demo)}
    data = (json.dumps(record, sort_keys=True) + "\n").encode("ascii")
    on_link = None if created is None else lambda: created.append((path, dir_fd))
    if dir_fd is not None and _key_files._LINK_AT:
        made = _publish_exclusive_at(
            path.name, data, mode=0o644, dir_fd=dir_fd, on_link=on_link
        )
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        made = _key_lock._publish_exclusive(path, data, mode=0o644, on_link=on_link)
    if not made:  # another caller published first
        _check_role_record(path, public_raw, demo=demo, data=_role_bytes(path, dir_fd))
    return made


def _public_raw(key: Ed25519PrivateKey | Ed25519PublicKey) -> bytes:
    public = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    return public.public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )


def _read_role_record(path: Path, data: bytes | None = None) -> tuple[bytes, bool]:
    """The raw public key and role the record at ``path`` (or ``data``,
    already read from it) names, so one key is one key however its hex is
    spelled. ``FileNotFoundError`` when there is none; ``ValueError`` for
    one that cannot be read, repeats a key, or does not name one Ed25519
    public key and a boolean role."""
    try:
        current = _read_record(path, data)
        hex_key, demo = current["public_key_hex"], current["demo"]  # type: ignore[index]
        if not isinstance(hex_key, str) or not isinstance(demo, bool):
            raise TypeError("public_key_hex must be a string and demo a boolean")
        raw = bytes.fromhex(hex_key)
        Ed25519PublicKey.from_public_bytes(raw)
    except FileNotFoundError:
        raise
    except (OSError, ValueError, RecursionError, KeyError, TypeError) as exc:
        raise ValueError(
            f"key role record {path} is unreadable or damaged; refusing to replace it"
        ) from exc
    return raw, demo


def _check_role_record(
    path: Path, public_raw: bytes, *, demo: bool, data: bytes | None = None
) -> None:
    """Refuse the role record at ``path`` (or ``data``, already read from
    it) unless it names this key with this role. ``FileNotFoundError`` when
    there is none."""
    recorded = _read_role_record(path, data)
    if recorded[0] != public_raw:
        raise ValueError(f"key role record {path} names another key")
    if recorded[1] is not bool(demo):
        raise ValueError(
            f"{path} records a {'demo' if recorded[1] else 'non-demo'} key;"
            " a key never changes role"
        )


def _refuse_other_role(
    data_dir: Path, fingerprint: str, recorded: bool | None, demo: bool
) -> None:
    if recorded is not None and recorded is not bool(demo):
        raise ValueError(
            f"{_issuer_path(data_dir, fingerprint)} records this key as a "
            f"{'demo' if recorded else 'non-demo'} key; a key never"
            " changes role"
        )


def check_role_slot(
    key: Ed25519PrivateKey | Ed25519PublicKey,
    path: Path,
    *,
    demo: bool,
    data: bytes | None = None,
) -> None:
    """Refuse ``key`` for this role when the role record at ``path`` (or
    ``data``, already read from it) records it with the other role, or
    cannot be read. No record, or a valid one naming another key, passes."""
    public_raw = _public_raw(key)
    try:
        _check_role_record(path, public_raw, demo=demo, data=data)
    except FileNotFoundError:
        pass
    except ValueError:
        if not _names_another_key(path, public_raw, data):
            raise


def _names_another_key(path: Path, public_raw: bytes, data: bytes | None) -> bool:
    """Whether the role record at ``path`` (or ``data``) is a whole, valid
    record that names a key other than this one. Any record that cannot be
    read or is damaged may be about this key, so it is not."""
    try:
        return _read_role_record(path, data)[0] != public_raw
    except (OSError, ValueError):
        return False


def remember_issuer(data_dir: Path, key: Ed25519PrivateKey, *, demo: bool) -> None:
    """Record ``key``'s public half and its role, written atomically
    together, so neither is ever read without the other. A key archived
    with the other role is refused: its role never changes."""
    path = _issuer_path(data_dir, fingerprint_of(key.public_key()))
    _publish_role_record(path, key, demo=demo)


def archived_issuer(
    data_dir: Path, fingerprint: str
) -> tuple[Ed25519PublicKey, bool] | None:
    """The public key and recorded role of an issuer ``data_dir`` archived;
    ``None`` for a key it never recorded, or one archived without a role (a
    bare ``.pub``), or unreadably, whose receipts are ambiguous."""
    try:
        return _read_issuer(data_dir, fingerprint)
    except (FileNotFoundError, ValueError):
        return None


def _archived_role(data_dir: Path, fingerprint: str) -> bool | None:
    """The role ``data_dir`` archived for ``fingerprint``; ``None`` only when
    there is no such record. One that cannot be read, or is damaged, raises
    ``ValueError``: binding a role never treats it as absent."""
    try:
        return _read_issuer(data_dir, fingerprint)[1]
    except FileNotFoundError:
        return None


def _read_issuer(
    data_dir: Path, fingerprint: str, data: bytes | None = None
) -> tuple[Ed25519PublicKey, bool]:
    """``FileNotFoundError`` when ``data_dir`` archived no such issuer;
    ``ValueError`` for any record there (or ``data``, already read from it)
    that cannot be read or is damaged."""
    path = _issuer_path(data_dir, fingerprint)
    try:
        record = _read_record(path, data)
        demo = record["demo"]  # type: ignore[index]
        public_key = Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(record["public_key_hex"])  # type: ignore[index]
        )
    except FileNotFoundError:
        # Windows reports an ``issuers`` that is a file this way too.
        if path.parent.exists() and not path.parent.is_dir():
            raise ValueError(f"{path.parent} is not a directory") from None
        raise
    except (OSError, ValueError, RecursionError, KeyError, TypeError) as exc:
        raise ValueError(f"issuer record {path} is unreadable or damaged") from exc
    # A record named for this issuer that holds another key is no issuer.
    if not isinstance(demo, bool) or fingerprint_of(public_key) != fingerprint:
        raise ValueError(f"issuer record {path} is damaged")
    return public_key, demo
