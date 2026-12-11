"""Seal a whole bundle or recording directory under one authenticated index.

A compiled bundle and a recording are both directories of files, and most of
those files can hold patient data: screen pixels, typed values, page text,
request and response bodies. This module encrypts all of them.

A *sealed set* is a directory with a plaintext header file,
``.openadapt-sealed.json``. A v1 header holds the scrypt salt and
parameters; a v2 header holds an authenticated wrapped data key and its fresh
set identity. Both carry an *index* sealed with AES-256-GCM under the data key. The index lists every
other file in the directory with the SHA-256 of its bytes on disk. Opening a
sealed set:

- derives the key once and authenticates the index, so a wrong key or an
  edited header fails here;
- refuses the directory if a file is present that the index does not list, or
  a listed file is missing, so nothing can be added or dropped;
- checks each file's on-disk SHA-256 against the index before decrypting it,
  so nothing can be swapped, including for an older ciphertext of the same
  file;
- decrypts in memory only. Each file is sealed with its set-relative path in
  the associated data, so a ciphertext cannot be renamed or moved between sets.

The ``set_digest`` is the SHA-256 of the canonical index. It names the exact
file set, and ``seal`` prints it.

Every file kind is classified in :data:`BUNDLE_FILES`,
:data:`RECORDING_FILES`, :data:`RUN_FILES`, :data:`LIBRARY_FILES` and
:data:`SANITIZED_FILES`. Writing into a sealed set refuses a file the
inventory does not know, rather than passing it through. ``structural`` files
hold only hashes, counts and format markers and stay readable without the key;
every other file is encrypted.

Callers read and write through the path-based helpers at the end of this
module (:func:`read_bytes`, :func:`write_bytes`, :func:`append_line` and so
on). Given an ordinary path they behave like :mod:`pathlib`; given a path
inside a sealed set, or inside a directory a :class:`SealedSetWriter` is
writing, they decrypt or encrypt in memory. That keeps the command code the
same for plain and sealed input.

Primitives come from :mod:`openadapt_flow.crypto` (scrypt and AES-256-GCM from
the ``cryptography`` package); nothing here is a new primitive.
"""

from __future__ import annotations

import base64
import errno
import fnmatch
import hashlib
import io
import json
import os
import re
import secrets
import stat
import threading
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath
from typing import Any, Callable, Final, Iterator, Literal, Optional

from openadapt_flow import crypto
from openadapt_flow.private_file import _create_private, open_binary
from openadapt_flow.private_file import read_regular_file as _read_entry
from openadapt_flow.sealed_maintenance import MaintenanceError, mutation_lock

HEADER: Final[str] = ".openadapt-sealed.json"
FORMAT: Final[str] = "openadapt-flow-sealed-set"
FORMAT_VERSION: Final[int] = 1
SEALED_SUFFIX: Final[str] = ".enc"
#: Format version 3: a per-set data key wrapped to a bucket key
#: (:mod:`openadapt_flow.key_hierarchy`), Tink streaming payload.
ENVELOPE_VERSION: Final[int] = 3
_LEGACY_DERIVATION_FIELDS: Final[frozenset[str]] = frozenset(
    {"salt", "kdf", "kdf_n", "kdf_r", "kdf_p"}
)
_V2_WRAPPING_FIELDS: Final[frozenset[str]] = frozenset(
    {"wrapped_key", "key_id", "data_key_id"}
)
#: Fields only a version 3 header carries: a legacy label on a header with
#: any of them would skip its MAC check.
_V3_ONLY_FIELDS: Final[frozenset[str]] = frozenset(
    {"set_id", "key_ref", "stanzas", "mac", "bucket_mac", "bucket_record"}
    | {"payload", "records", "key_archive", "shredded", "shred_record"}
)

Kind = Literal["bundle", "recording", "run", "library", "sanitized"]
Codec = Literal["set", "plain", "external"]
#: ``export`` is a plaintext file a person asked for (the receipt page),
#: kept beside an encrypted run and recorded in the plaintext ledger.
Classification = Literal["phi", "structural", "export"]

_INDEX_AAD: Final[bytes] = b"openadapt-flow/sealed-set/index/"
_FILE_AAD: Final[bytes] = b"openadapt-flow/sealed-set/file/"

#: Environment variable naming the passphrase for recordings. When it is not
#: set, :data:`openadapt_flow.crypto.ENV_KEY` is used, so one deployment key
#: covers recordings and bundles.
RECORDING_ENV_KEY: Final[str] = "OPENADAPT_RECORDING_KEY"


class SealedSetError(ValueError):
    """A sealed set is malformed, incomplete or was changed after sealing."""


class SealedSetReplaced(SealedSetError):
    """The directory a write was bound to is no longer at the set's path (a
    run renamed away and another put at its name): nothing was written."""


class SealedSetKeyError(SealedSetError):
    """A sealed set was found but no key was configured to open it."""


class SealedSetRestoreRequired(SealedSetKeyError):
    """Only the recovery code opens this set; it opens only through an
    explicit restore (:func:`restore`)."""


@dataclass(frozen=True)
class FileKind:
    """One kind of file a bundle or recording can contain."""

    pattern: str
    classification: Classification
    holds: str


# The inventory (docs/phi_at_rest.md prints it). A set-relative POSIX path
# takes the first entry whose ``fnmatch`` pattern it fits; ``*`` also crosses
# ``/``. A path that fits no entry is unknown and is refused when sealing.
BUNDLE_FILES: Final[tuple[FileKind, ...]] = (
    FileKind(
        "workflow.json",
        "phi",
        "the compiled program: target labels, typed literals, landmark text, "
        "structural selectors, URLs, effect values, data-source rows, "
        "parameter defaults, window titles",
    ),
    FileKind(
        "templates/*",
        "phi",
        "pixel crops of the recorded screen (targets, expected regions, drag "
        "ends, identifier crops) and the layout fingerprint",
    ),
    FileKind(
        "manifest.json",
        "structural",
        "SHA-256 digests, compiler version and certification provenance",
    ),
    FileKind("workflow.py", "phi", "a readable rendering of workflow.json"),
    FileKind(
        "compile_notes.json", "phi", "gesture rewrites the compiler made, by step"
    ),
    FileKind("param_hygiene.json", "phi", "dropped checks with masked matched text"),
    FileKind(
        "sections.json",
        "phi",
        "named groups of steps: titles from interface text and field labels",
    ),
    FileKind(
        "param_proposals.json",
        "phi",
        "proposed parameters: field labels and partly masked examples",
    ),
    FileKind(
        "annotations.json",
        "phi",
        "model annotations, including raw example values and labels",
    ),
    FileKind(
        "api_proposal.json",
        "phi",
        "API-step proposal reasons, which can quote screen text and URL paths",
    ),
    FileKind(
        "effect_contract.yaml",
        "phi",
        "a scaffolded effect contract with observed and typed values",
    ),
    FileKind("undo-lineage.json", "phi", "prior content digests of undo bundles"),
    FileKind(
        "record-check-binding.json", "phi", "record-check coverage by step and field"
    ),
    FileKind(
        "qualification-proposal.json",
        "phi",
        "qualification pins (app origin), failure matrix and suggestions",
    ),
    FileKind(
        "qualification-admission.local-dev.json",
        "phi",
        "a local-development admission record",
    ),
    FileKind(
        "qualification-proposal.draft.json",
        "phi",
        "an admission's draft check proposal",
    ),
    FileKind(
        "admission-decision.json",
        "phi",
        "a signed admission decision with the decider's identity",
    ),
    FileKind(
        "admission.json",
        "phi",
        "a signed admission manifest, which can carry read-back values",
    ),
    FileKind("jit_draft.json", "phi", "draft state of a just-in-time program"),
    FileKind(
        "teach-authorization/*",
        "phi",
        "the person-signed teach authorization the program was taught under",
    ),
    FileKind("admit.json", "phi", "authoring admission with the local login name"),
    FileKind("openadapt-card.json", "phi", "operator-written name, purpose and inputs"),
    FileKind(
        "repair/*",
        "phi",
        "repair candidates: old and new anchors with their screen text",
    ),
    FileKind("qualification/*", "phi", "qualification cases, inputs and reports"),
    FileKind("evidence/*", "phi", "run evidence a command copied into the bundle"),
    FileKind("narration.json", "phi", "the recording's scrubbed narration"),
)

RECORDING_FILES: Final[tuple[FileKind, ...]] = (
    FileKind(
        "events.jsonl",
        "phi",
        "every action: typed text, field labels, structural locators, page "
        "URL and title, and system-of-record rows when a reader was attached",
    ),
    FileKind("frames/*", "phi", "before and after screenshots of every action"),
    FileKind(
        "meta.json",
        "phi",
        "app URL, parameter example values, window title, identifier region, "
        "task description",
    ),
    FileKind(
        "network.jsonl",
        "phi",
        "request URLs, form fields and bodies, response bodies",
    ),
    FileKind(
        "sor_snapshots.json",
        "phi",
        "system-of-record rows read before and after the recording",
    ),
    FileKind("verify.proposed.yaml", "phi", "effects proposed from the record diff"),
    FileKind("check.json", "phi", "a demonstrated check: marked fields and reset"),
    FileKind(
        "check.proposed.json",
        "phi",
        "a check proposed from a recorded look-up, with screen text and regions",
    ),
    FileKind(
        "readback.proposed.yaml",
        "phi",
        "a desktop read-back proposed from a recorded look-up",
    ),
    FileKind(
        "record_check.proposed.yaml", "phi", "a proposed record check with values"
    ),
    FileKind("record_check.proof.json", "phi", "record-check fault proof"),
    FileKind("identity.proposed.json", "phi", "proposed identity with record text"),
    FileKind(
        "effect_contract.yaml",
        "phi",
        "a scaffolded effect contract with observed values",
    ),
    FileKind("distill.json", "phi", "a distillation report"),
    FileKind("narration.json", "phi", "what the person said, scrubbed"),
    FileKind(
        ".openadapt-approval.json", "phi", "approval answers about recorded steps"
    ),
    FileKind(
        ".openadapt-sanitization.json", "phi", "redaction manifest of a derivative"
    ),
)

#: A run directory written while executing a sealed bundle. Every file is
#: encrypted; ``checkpoints/`` holds the durable store's own AES-GCM
#: containers, which the run set adopts as they are.
RUN_FILES: Final[tuple[FileKind, ...]] = (
    FileKind(".durable_run.claim", "structural", "run id and namespace claim"),
    FileKind(".durable_state.lock", "structural", "an empty lock file"),
    FileKind(
        ".attended_capability.key",
        "structural",
        "a random per-run capability secret (no recorded data)",
    ),
    FileKind(".attended_action.lease", "structural", "an action lease marker"),
    FileKind(
        "item-approval/approver-root.json",
        "structural",
        "the run's approver-root pin: a key fingerprint, key directory and "
        "roster head, written before the run (no record data)",
    ),
    FileKind(
        ".report_run_id",
        "structural",
        "the random UUID that makes reporting this run to Cloud idempotent",
    ),
    FileKind("*.lock", "structural", "a lock file"),
    # The receipt files stay readable without the key: they hold signatures,
    # outcomes, counts and SHA-256 digests over the plaintext report.json,
    # never its contents (docs/phi_at_rest.md, "Receipts").
    FileKind("seal.json", "structural", "the signed run receipt over report.json"),
    FileKind("seal.anchor.json", "structural", "the receipt's transparency-log proof"),
    FileKind("seal.tsa.json", "structural", "the receipt's timestamp record"),
    FileKind("seal.tsr", "structural", "the receipt's RFC 3161 timestamp token"),
    FileKind("seal.publish.json", "structural", "where the public receipt was posted"),
    FileKind("public-seal.json", "structural", "the allow-listed public card"),
    FileKind("receipt.json", "structural", "the allow-listed run receipt"),
    FileKind("receipt.md", "structural", "the allow-listed run receipt as text"),
    FileKind("receipt.png", "structural", "the allow-listed run receipt as an image"),
    # The run summary is the allow-listed receipt under its Flow 3.5 name
    # (receipt.json now holds the signed receipt): outcomes, counts and
    # digests, no record text. receipt.write_receipt writes it through the set.
    FileKind("run-summary.json", "structural", "the allow-listed run summary"),
    FileKind("run-summary.md", "structural", "the allow-listed run summary as text"),
    FileKind(
        "run-summary.png", "structural", "the allow-listed run summary as an image"
    ),
    FileKind(
        "seal.html",
        "export",
        "the receipt page a person opens; it embeds report.json, so it is a "
        "plaintext copy of the run's inputs, named on stderr and in the ledger",
    ),
    FileKind("checkpoints/*", "phi", "durable checkpoints (already encrypted)"),
    FileKind(
        "*",
        "phi",
        "run report, step screenshots, identity and resolution crops, "
        "transition frames, read-back evidence, escalations",
    ),
)


#: A skill library written by ``teach`` (:mod:`openadapt_flow.learning.library`).
LIBRARY_FILES: Final[tuple[FileKind, ...]] = (
    FileKind(
        "skills.json",
        "phi",
        "every learned program version (target labels, typed literals, screen "
        "text, crop paths) and the execution traces it was learned from",
    ),
)

#: The sanitized review copy ``push`` makes of a sealed source
#: (:mod:`openadapt_flow.sanitized_artifact`). Scrubbing is best effort until a
#: person approves it, so every file stays encrypted.
SANITIZED_FILES: Final[tuple[FileKind, ...]] = (
    FileKind(
        ".openadapt-sanitization.json",
        "phi",
        "the redaction manifest: file names, hashes and redaction records",
    ),
    FileKind(".openadapt-approval.json", "phi", "the reviewer's approval"),
    FileKind(
        "*",
        "phi",
        "the scrubbed copy of each recording or bundle file, before review",
    ),
)

_INVENTORIES: Final[dict[str, tuple[FileKind, ...]]] = {
    "bundle": BUNDLE_FILES,
    "recording": RECORDING_FILES,
    "run": RUN_FILES,
    "library": LIBRARY_FILES,
    "sanitized": SANITIZED_FILES,
}


def inventory(kind: Kind) -> tuple[FileKind, ...]:
    return _INVENTORIES[kind]


def classify(kind: Kind, rel: str) -> Optional[FileKind]:
    """The inventory entry for ``rel``, or ``None`` for an unknown file."""
    for entry in inventory(kind):
        if fnmatch.fnmatchcase(rel, entry.pattern):
            return entry
    return None


# -- keys ---------------------------------------------------------------------


def recording_key(explicit: Optional[str] = None) -> Optional[str]:
    """The passphrase for recordings: explicit, then the recording variable,
    then the bundle variable, then the local key. ``None`` only under the
    plaintext opt-out."""
    if explicit:
        return explicit
    return os.environ.get(RECORDING_ENV_KEY) or crypto.resolve_key(None)


def passphrase_for(kind: str, explicit: Optional[str] = None) -> Optional[str]:
    if kind == "recording":
        return recording_key(explicit)
    if explicit:
        return explicit
    return output_bundle_key()


def output_bundle_key() -> Optional[str]:
    """The key for a bundle Flow writes: ``OPENADAPT_BUNDLE_KEY``, else
    ``OPENADAPT_RECORDING_KEY`` (a deployment that sets only the recording
    key keeps its bundles under it), else the local key."""
    return (
        os.environ.get(crypto.ENV_KEY)
        or os.environ.get(RECORDING_ENV_KEY)
        or crypto.resolve_key(None)
    )


def missing_key_message(root: Path | str, kind: str) -> str:
    variable = (
        f"{RECORDING_ENV_KEY} or {crypto.ENV_KEY}"
        if kind == "recording"
        else crypto.ENV_KEY
    )
    return (
        f"{root} is an encrypted {kind}; set {variable} to the key it was "
        "sealed with. Nothing was read."
    )


def _require_passphrase(root: Path, kind: str, key: Optional[str]) -> Optional[str]:
    """The passphrase to open ``root`` with. A version 3 set needs none (its
    recipients may be this computer's device identity), so None is allowed
    there; an older set without a passphrase refuses here."""
    resolved = passphrase_for(kind, key) or crypto.resolve_read_key(None)
    if resolved:
        return resolved
    try:
        if read_header(root).get("version") == ENVELOPE_VERSION:
            return None
    except SealedSetError:
        pass
    raise SealedSetKeyError(missing_key_message(root, kind))


def _file_aad(kind: str, rel: str) -> bytes:
    return _FILE_AAD + kind.encode("ascii") + b"/" + rel.encode("utf-8")


def _index_aad(kind: str) -> bytes:
    return _INDEX_AAD + kind.encode("ascii")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _check_rel(rel: str) -> str:
    path = PurePosixPath(rel)
    if path.is_absolute() or ".." in path.parts or rel in ("", "."):
        raise SealedSetError(f"refusing an unsafe path in a sealed set: {rel!r}")
    if path.name == HEADER:
        raise SealedSetError("the sealed-set header is not a data file")
    return path.as_posix()


def _physical(rel: str, codec: Codec) -> str:
    return rel + SEALED_SUFFIX if codec == "set" else rel


def _canonical(files: dict[str, dict[str, str]]) -> bytes:
    return json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _atomic_write(path: Path, data: bytes, *, dir_fd: Optional[int] = None) -> None:
    """Replace ``path`` with ``data`` (ciphertext or structural only). With
    ``dir_fd`` (an open handle on ``path``'s directory) by its name in that
    directory alone: a directory put at ``path``'s parent meanwhile is never
    written into."""
    if dir_fd is not None:
        staged = f".{path.name}.{secrets.token_hex(6)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            with os.fdopen(
                open_binary(staged, flags, 0o666, dir_fd=dir_fd), "wb"
            ) as fh:
                fh.write(data)
            os.replace(staged, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(staged, dir_fd=dir_fd)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def _disk_files(root: Path, root_fd: Optional[int] = None) -> list[str]:
    """Every file under ``root`` except the header. A subdirectory that is
    itself a sealed set (an undo run inside a run directory) is a separate,
    separately verified set and is skipped. With ``root_fd`` (an open handle
    on ``root``) every directory is listed through handles from it alone
    (:func:`_disk_files_at`), never by a path."""
    if root_fd is not None:
        return _disk_files_at(root_fd)
    out: list[str] = []

    def unreadable(exc: OSError) -> None:
        # A directory that can't be listed can't be checked against the
        # index, so the set can't be verified.
        raise SealedSetError(f"sealed set has an unreadable directory: {exc}")

    for current, dirnames, filenames in os.walk(
        root, onerror=unreadable, followlinks=False
    ):
        here = Path(current)
        for name in dirnames:
            if (here / name).is_symlink():
                raise SealedSetError(
                    "sealed set contains a symlink: "
                    f"{(here / name).relative_to(root).as_posix()}"
                )
        dirnames[:] = [name for name in dirnames if not is_sealed(here / name)]
        for name in filenames:
            path = here / name
            rel = path.relative_to(root).as_posix()
            if path.is_symlink() or not path.is_file():
                raise SealedSetError(f"sealed set contains a non-file entry: {rel}")
            if rel != HEADER:
                out.append(rel)
    return sorted(out)


def _disk_files_at(root_fd: int) -> list[str]:
    """:func:`_disk_files` of the directory open as ``root_fd``: each
    directory below opened from its parent's handle without following a
    link, so a directory put at the set's name meanwhile is never listed."""
    out: list[str] = []
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)

    def walk(fd: int, prefix: str) -> None:
        try:
            with os.scandir(fd) as entries:
                listed = sorted(
                    (entry.name, entry.stat(follow_symlinks=False)) for entry in entries
                )
        except OSError as exc:
            raise SealedSetError(
                f"sealed set has an unreadable directory: {exc}"
            ) from exc
        for name, found in listed:
            rel = f"{prefix}{name}"
            if stat.S_ISLNK(found.st_mode):
                if _is_at(name, fd, stat.S_ISDIR, follow=True):
                    raise SealedSetError(f"sealed set contains a symlink: {rel}")
                raise SealedSetError(f"sealed set contains a non-file entry: {rel}")
            if stat.S_ISDIR(found.st_mode):
                try:
                    sub = open_binary(name, flags, dir_fd=fd)
                except OSError as exc:
                    raise SealedSetError(
                        f"sealed set has an unreadable directory: {exc}"
                    ) from exc
                try:
                    if not _is_at(HEADER, sub, stat.S_ISREG, follow=True):
                        walk(sub, f"{rel}/")
                finally:
                    os.close(sub)
            elif not stat.S_ISREG(found.st_mode):
                raise SealedSetError(f"sealed set contains a non-file entry: {rel}")
            elif rel != HEADER:
                out.append(rel)

    walk(root_fd, "")
    return sorted(out)


def _is_at(
    name: str,
    dir_fd: Optional[int],
    kind: Callable[[int], bool],
    *,
    follow: bool = False,
) -> bool:
    """Whether ``name`` (in ``dir_fd`` when given) is there and of ``kind``
    (``stat.S_ISREG``, ``stat.S_ISDIR``, or anything for ``bool``)."""
    try:
        found = os.stat(name, dir_fd=dir_fd, follow_symlinks=follow)
    except OSError:
        return False
    return bool(kind(found.st_mode))


#: What an interrupted write leaves beside a file of the set: the spare a
#: :meth:`SealedSetWriter.commit` keeps of the file it replaces (or, for a
#: file the set did not hold, a marker holding :data:`_NEW_ENTRY`), and the
#: staging file of :func:`_atomic_write`. Neither is ever a file of the set.
_SPARE: Final = re.compile(r"\.(.+)\.[0-9a-f]{12}\.rollback")
_NEW_ENTRY: Final = b"OPENADAPT-SEALED-NEW-ENTRY/1\n"
#: The header a commit replaces, kept beside it (:data:`_SPARE`'s shape for
#: :data:`HEADER`) until the commit is whole: one still there means the
#: commit never finished, and the next open puts it back
#: (:func:`_restore_header_spare`).
_HEADER_SPARE: Final = re.compile(rf"\.{re.escape(HEADER)}\.[0-9a-f]{{12}}\.rollback")
_STAGED: Final = re.compile(r"\.(.+)\.[0-9a-f]{12}\.tmp")

#: ``os.link`` errors of a file system without hard links (FAT, exFAT, some
#: network mounts): the spare is copied instead.
_NO_HARD_LINKS: Final = frozenset(
    code
    for code in (
        getattr(errno, name, None)
        for name in ("EOPNOTSUPP", "ENOTSUP", "EXDEV", "EPERM", "EINVAL", "ENOSYS")
    )
    if code is not None
)


def _leftover(rel: str) -> bool:
    """Whether ``rel`` is a spare or staging file an interrupted write left."""
    name = rel.rsplit("/", 1)[-1]
    return bool(_SPARE.fullmatch(name) or _STAGED.fullmatch(name))


def _recover_leftovers(
    root: Path,
    indexed: Optional[dict[str, dict[str, str]]],
    present: list[str],
    root_fd: Optional[int] = None,
    key: Optional[Any] = None,
) -> None:
    """Finish what an interrupted write left in ``root``, under its mutation
    lock: a staging file is removed (nothing names it); a spare the
    authenticated ``indexed`` entry still names, beside a file it no longer
    matches (cut off before the index was written), is renamed back over
    that file; one the file beside it already supersedes (cut off after) is
    removed. A new-entry marker whose file the index does not name (a first
    insertion cut off before the index) is removed with that file; one the
    index names is removed alone. In an unfinished set (no index, so no
    commit was ever published) a spare that is a file of the set, one that
    authenticates under its ``key`` at its own path or a structural file,
    is the file its commit replaced and is renamed back. A spare none of
    these, refuses (:class:`SealedSetError`), as does a directory that
    can't be changed. A prior header kept beside the header
    (:data:`_HEADER_SPARE`) is never a payload spare: it is left to
    :func:`_recover_interrupted`.
    With ``root_fd`` (an open handle on ``root``) every name is looked at,
    read, renamed and removed in that directory alone, never by a path: a
    directory put at ``root``'s name meanwhile (another writer's, its live
    spares and staging files in it) is never touched."""

    def at(rel: str) -> str:
        return rel if root_fd is not None else os.fspath(root / rel)

    by_physical = {
        _physical(rel, e["codec"]): e  # type: ignore[arg-type]
        for rel, e in (indexed or {}).items()
    }
    try:
        for rel in present:
            head, _, name = rel.rpartition("/")
            if _STAGED.fullmatch(name):
                os.unlink(at(rel), dir_fd=root_fd)
                continue
            spare = _SPARE.fullmatch(name)
            if spare is None or (not head and _HEADER_SPARE.fullmatch(name)):
                continue
            target = f"{head}/{spare.group(1)}" if head else spare.group(1)
            entry = by_physical.get(target)
            live = at(target)
            if entry is not None and _is_at(live, root_fd, stat.S_ISREG):
                if _sha256(_read_entry(Path(live), dir_fd=root_fd)) == entry["sha256"]:
                    os.unlink(at(rel), dir_fd=root_fd)  # committed: stale
                    continue
            kept = _read_entry(Path(at(rel)), dir_fd=root_fd)
            if not kept and not _is_at(live, root_fd, bool):
                # Empty: a marker cut off before its bytes, never a spare (a
                # spare's file was linked or copied whole). An empty file its
                # owner removed is never brought back by it.
                os.unlink(at(rel), dir_fd=root_fd)
                continue
            if entry is not None and _sha256(kept) == entry["sha256"]:
                # The index never moved on.
                _put_back(at(rel), live, root_fd)
                continue
            if kept == _NEW_ENTRY or (
                _NEW_ENTRY.startswith(kept) and not _is_at(live, root_fd, bool)
            ):
                # A new-entry marker (or one cut off before its bytes, an
                # older writer's, beside no file): the insertion never
                # reached the index, even of a name an older index listed
                # and that was removed since. It is undone.
                with suppress(FileNotFoundError):
                    os.unlink(live, dir_fd=root_fd)
                os.unlink(at(rel), dir_fd=root_fd)
                continue
            if indexed is None and _prior_unindexed(key, target, kept):
                # Unfinished: the commit that kept it never published an
                # index, so the file it replaced is put back.
                _put_back(at(rel), live, root_fd)
                continue
            raise SealedSetError(
                f"{root} holds {rel}, left by an interrupted write, that its "
                "sealed index does not authenticate"
            )
    except OSError as exc:
        raise SealedSetError(
            f"{root} holds what an interrupted write left, and it can't be "
            f"recovered: {exc}"
        ) from exc


def _restore_header_spare(
    root: Path, present: list[str], root_fd: Optional[int] = None
) -> bool:
    """Put back the header a commit kept beside :data:`HEADER` and never
    removed (:meth:`SealedSetWriter._write_header`), under the set's
    mutation lock; whether one was there. Its presence means the commit
    never finished (cut off between keeping it and removing it, or its
    restore failed): it is renamed over the header (no new disk block), or
    removed when it is the header still (cut off before the rename), and
    the commit's payload spare or marker is then recovered against the
    prior index as any interrupted write is. More than one refuses
    (:class:`SealedSetError`), as does a directory that can't be changed.
    With ``root_fd`` every step is by name in that open directory alone."""
    spares = [rel for rel in present if _HEADER_SPARE.fullmatch(rel)]
    if not spares:
        return False
    if len(spares) > 1:
        raise SealedSetError(
            f"{root} holds more than one prior header left by interrupted "
            "commits: " + ", ".join(spares)
        )
    spare = spares[0] if root_fd is not None else os.fspath(root / spares[0])
    header = HEADER if root_fd is not None else os.fspath(root / HEADER)
    try:
        _put_back(spare, header, root_fd)
    except OSError as exc:
        raise SealedSetError(
            f"{root} holds a prior header an interrupted commit left, and it "
            f"can't be put back: {exc}"
        ) from exc
    return True


def _put_back(spare: str, live: str, dir_fd: Optional[int] = None) -> None:
    """Rename ``spare`` back over ``live``, or remove it when both are names
    of one file (a spare linked, cut off before its file was replaced): a
    rename between two names of one file does nothing, leaving the spare.
    With ``dir_fd`` both are names in that open directory alone."""
    kept = os.stat(spare, dir_fd=dir_fd, follow_symlinks=False)
    try:
        found = os.stat(live, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        found = None
    if found is not None and os.path.samestat(kept, found):
        os.unlink(spare, dir_fd=dir_fd)
    else:
        os.replace(spare, live, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


def _prior_unindexed(key: Optional[Any], physical: str, kept: bytes) -> bool:
    """Whether ``kept`` may be the run file ``physical`` of an unfinished
    set: its own ciphertext at that path, or a structural file."""
    if _own_sealed(key, physical, kept) is not None:
        return True
    try:
        entry = classify("run", _check_rel(physical))
    except SealedSetError:
        return False
    return entry is not None and entry.classification in ("structural", "export")


#: A run's plain files the durable store writes in place, beside the set's
#: index (its claim, attended capability secret and action lease); with the
#: run's lock files they are the only plain files that change on disk
#: outside the set's own writes.
_DURABLE_STORE_FILES: Final = frozenset(
    {".durable_run.claim", ".attended_capability.key", ".attended_action.lease"}
)


def _changes_outside_the_set(kind: str, rel: str, codec: str) -> bool:
    """Whether ``rel`` may change on disk outside the set's own writes:
    another store's ciphertext (``external``), or a run's lock file or a
    plain file the durable store writes in place. Every other file (a
    receipt, a manifest) changes only through the set."""
    return codec == "external" or (
        kind == "run" and (rel in _DURABLE_STORE_FILES or _is_lock_file(rel))
    )


def _header_key(
    header: dict[str, object], passphrase: Callable[[str], Optional[str]]
) -> Any:
    """``header``'s set key. A version 3 header opens through its own
    recipients, so no passphrase is asked for (asking reads the header on
    disk by path, which may be the corrupt one a commit left)."""
    if header.get("version") == ENVELOPE_VERSION:
        return _derive(header, None)
    return _derive(header, passphrase(str(header["kind"])))


def _committed_whole(
    root: Path,
    root_fd: Optional[int],
    passphrase: Callable[[str], Optional[str]],
    proven: bool = False,
) -> bool:
    """Whether the header on disk holds an index that authenticates and
    whose files (sealed and plain alike) are all at their paths, holding
    the bytes it records: a commit cut off once its index was on disk,
    which stands. Only a file that changes outside the set's own writes
    (:func:`_changes_outside_the_set`) is not checked; any other file
    missing or holding other bytes (a commit that rolled it back) means
    the commit was not published, finished set or not. A key that can't open the
    set (:class:`SealedSetKeyError`) is raised; one that opens no index
    on disk is raised too unless the kept header already ``proven`` it the
    set's key (then the header on disk is no commit of this set)."""

    def at(rel: str) -> Path:
        return Path(rel) if root_fd is not None else root / rel

    try:
        header = parse_header_bytes(_read_entry(at(HEADER), dir_fd=root_fd))
    except (OSError, ValueError):
        return False
    if not isinstance(header.get("index"), str):
        return False
    kind = str(header.get("kind"))
    try:
        files = _open_index(root, header, _header_key(header, passphrase))
    except SealedSetKeyError:
        raise
    except (ValueError, KeyError, SealedSetError, crypto.CryptoError):
        if proven:
            return False
        raise
    for rel, entry in files.items():
        codec = entry["codec"]
        if _changes_outside_the_set(kind, rel, codec):
            continue
        try:
            raw: Optional[bytes] = _read_entry(
                at(_physical(rel, codec)),  # type: ignore[arg-type]
                dir_fd=root_fd,
            )
        except OSError:
            raw = None
        if raw is None or _sha256(raw) != entry["sha256"]:
            return False
    return True


def _kept_header_proven(
    root: Path,
    root_fd: Optional[int],
    spare: str,
    passphrase: Callable[[str], Optional[str]],
) -> bool:
    """Open the prior header a commit kept (``spare``) and its index, if
    any, with the caller's key, and say whether that proved the key the
    set's. Whatever does not open it (a missing, locked or foreign key, a
    wrong passphrase) is raised before anything on disk is changed."""
    try:
        raw = _read_entry(
            Path(spare) if root_fd is not None else root / spare, dir_fd=root_fd
        )
    except OSError as exc:
        raise SealedSetError(
            f"{root} holds a prior header an interrupted commit left, and it "
            f"can't be read: {exc}"
        ) from exc
    header = parse_header_bytes(raw)
    set_key = _header_key(header, passphrase)
    if not isinstance(header.get("index"), str):
        # A version 3 header's MAC proves its key; an older one's none.
        return header.get("version") == ENVELOPE_VERSION
    _open_index(root, header, set_key)
    return True


def _recover_interrupted(
    root: Path,
    present: list[str],
    root_fd: Optional[int],
    passphrase: Callable[[str], Optional[str]],
) -> None:
    """Finish an interrupted commit in ``root`` as one step, under its
    mutation lock, for every opener (:meth:`SealedSet.open` and a writer
    resumed on an unfinished set alike). A prior header kept beside the
    header is first opened with the caller's key (:func:`_kept_header_proven`):
    one that does not open it changes nothing. It is then removed when the
    header on disk already holds a whole index (:func:`_committed_whole`):
    the commit was published, and stands. Otherwise it is put back
    (:func:`_restore_header_spare`). Then every payload spare, marker and
    staging file is recovered against the header now on disk
    (:func:`_recover_leftovers`): against its index, or, in a set never
    finalized, against the set's key. ``passphrase`` gives the key for a
    set's kind. Nothing an interrupted write left survives, or this
    refuses (:class:`SealedSetError`)."""
    spares = [rel for rel in present if _HEADER_SPARE.fullmatch(rel)]
    whole = False
    if len(spares) == 1:
        proven = _kept_header_proven(root, root_fd, spares[0], passphrase)
        whole = _committed_whole(root, root_fd, passphrase, proven)
    if whole:
        name = spares[0] if root_fd is not None else os.fspath(root / spares[0])
        try:
            os.unlink(name, dir_fd=root_fd)
        except OSError as exc:
            raise SealedSetError(
                f"{root} holds a prior header a finished commit left, and it "
                f"can't be removed: {exc}"
            ) from exc
    else:
        _restore_header_spare(root, present, root_fd)
    present = _disk_files(root, root_fd)
    if not any(_leftover(rel) for rel in present):
        return
    try:
        raw = _read_entry(
            Path(HEADER) if root_fd is not None else root / HEADER, dir_fd=root_fd
        )
    except OSError as exc:
        raise SealedSetError(f"unreadable sealed-set header: {exc}") from exc
    header = parse_header_bytes(raw)
    set_key = _header_key(header, passphrase)
    indexed = (
        _open_index(root, header, set_key)
        if isinstance(header.get("index"), str)
        else None
    )
    _recover_leftovers(root, indexed, present, root_fd, set_key)


def _keep_spare(original: Path, spare: Path, dir_fd: Optional[int] = None) -> None:
    """Keep ``original``'s bytes as ``spare``: a hard link (no new disk
    block), or, on a file system without hard links, an owner-only copy
    made exclusively and fsynced before ``original`` is replaced. With
    ``dir_fd`` both are names in that open directory alone."""
    source, target = _in(original, dir_fd), _in(spare, dir_fd)
    try:
        os.link(source, target, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        return
    except OSError as exc:
        if exc.errno not in _NO_HARD_LINKS:
            raise
    _write_new_private(spare, _read_entry(Path(source), dir_fd=dir_fd), dir_fd)


def _in(path: Path, dir_fd: Optional[int]) -> str:
    """``path`` as named for an operation: its last component in the open
    directory ``dir_fd`` when given, else the whole path."""
    return path.name if dir_fd is not None else os.fspath(path)


def _write_new_private(path: Path, data: bytes, dir_fd: Optional[int] = None) -> None:
    """Make ``path`` owner-only, holding ``data``, whole or not at all: the
    bytes go into a staging file made exclusively (which recovery
    removes, :data:`_STAGED`), fsynced, and only then take the name, so a process cut
    off at any byte never leaves a partial marker or spare. With ``dir_fd``
    every step is by name in that open directory alone."""
    staged = _in(path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp"), dir_fd)
    descriptor = _create_private(staged, dir_fd)
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(descriptor, view) :]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(staged, _in(path, dir_fd), src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(staged, dir_fd=dir_fd)


def _require_root(root: Path, identity: Optional[tuple[int, int]]) -> None:
    """Refuse (:class:`SealedSetReplaced`) unless ``root`` is still the
    directory whose device and inode are ``identity`` (None: unbound)."""
    if identity is None:
        return
    try:
        found = os.lstat(root)
    except OSError as exc:
        raise SealedSetReplaced(f"{root} is gone: {exc}") from exc
    if not stat.S_ISDIR(found.st_mode) or (found.st_dev, found.st_ino) != identity:
        raise SealedSetReplaced(f"{root} is no longer the directory written to")


def _require_same(directory: Path, fd: int) -> None:
    """Refuse (:class:`SealedSetReplaced`) unless ``directory`` still names
    the directory open as ``fd``."""
    found = os.fstat(fd)
    _require_root(directory, (found.st_dev, found.st_ino))


def _require_pinned(payload: Optional["_Payload"]) -> None:
    """Refuse (:class:`SealedSetReplaced`) unless a pinned ``payload``'s
    directory is still at its name in the set: by name from the set's
    handle, the directory open as its handle (unpinned: nothing to check)."""
    if payload is None or payload.fd is None:
        return
    _require_same(payload.directory, payload.fd)


@contextmanager
def _pinned_lock(root: Path, identity: Optional[tuple[int, int]]) -> Iterator[None]:
    """``root``'s mutation lock; with ``identity`` (a pinned set) a root
    the lock finds replaced (``source_directory_replaced``, as it is taken,
    reentered or let go) refuses as :class:`SealedSetReplaced`."""
    try:
        with mutation_lock(root):
            yield
    except MaintenanceError as exc:
        if identity is None or str(exc) != "source_directory_replaced":
            raise
        raise SealedSetReplaced(
            f"{root} is no longer the directory written to"
        ) from exc


# -- header ------------------------------------------------------------------


@contextmanager
def _pinned_root(
    root: Path, identity: Optional[tuple[int, int]]
) -> Iterator[Optional[int]]:
    """A handle on the directory ``root`` (POSIX), opened without following
    a link and checked to be the directory whose device and inode are
    ``identity`` (:class:`SealedSetReplaced` otherwise), for writing into it
    by name in it alone: a directory renamed away and replaced at ``root``
    after this check is never written into. None when unbound, or where
    there are no directory handles (``root`` is then checked by name,
    :func:`_require_root`)."""
    if identity is None:
        yield None
        return
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_DIRECTORY"):
        _require_root(root, identity)
        yield None
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        handle = open_binary(root, flags)
    except OSError as exc:
        raise SealedSetReplaced(f"{root} is gone: {exc}") from exc
    try:
        found = os.fstat(handle)
        if (found.st_dev, found.st_ino) != identity:
            raise SealedSetReplaced(f"{root} is no longer the directory written to")
        yield handle
    finally:
        os.close(handle)


def _require_header(root: Path, identity: tuple[int, int]) -> None:
    """Refuse (:class:`SealedSetReplaced`) unless the directory pinned as
    ``identity`` (:func:`_pinned_root`) holds a header, looked at through
    its handle (by name where there are no directory handles)."""
    with _pinned_root(root, identity) as handle:
        try:
            if handle is None:
                found = os.lstat(root / HEADER)
            else:
                found = os.stat(HEADER, dir_fd=handle, follow_symlinks=False)
        except OSError as exc:
            raise SealedSetReplaced(f"{root} is no sealed set: {exc}") from exc
        if not stat.S_ISREG(found.st_mode):
            raise SealedSetReplaced(f"{root} holds no sealed-set header")


@dataclass(frozen=True)
class _Payload:
    """Where a payload is written (:func:`_pinned_payload`): ``directory``,
    and, when pinned, an open handle on it (``fd``) and on the set's
    directory (``root_fd``); every operation then names a file in ``fd``
    alone, never by a path."""

    directory: Path
    fd: Optional[int] = None
    root_fd: Optional[int] = None

    def name(self, path: Path) -> str:
        return _in(path, self.fd)


@contextmanager
def _pinned_payload(
    root: Path,
    rel: str,
    root_identity: Optional[tuple[int, int]],
    parent_identity: Optional[tuple[int, int]] = None,
) -> Iterator[_Payload]:
    """The directory holding ``rel`` in the set ``root``. With
    ``root_identity`` it is reached through handles alone: the set's
    directory opened and checked to be the one with that device and inode
    (:func:`_pinned_root`), then each directory below opened in turn
    without following a link (made when missing), the last one checked
    against ``parent_identity`` when given (a run of a bundle);
    :class:`SealedSetReplaced` otherwise. With ``parent_identity`` the run
    already exists, so nothing is made on the way to it: a component
    missing (one directory above it replaced by an empty one) refuses
    before any directory is made in the replacement. A directory put at
    either name after this is never written into. Unbound, or without directory
    handles, the directory is used by its path (checked by name against
    ``parent_identity``)."""
    head = rel.rpartition("/")[0]
    directory = root / head if head else root
    with _pinned_root(root, root_identity) as root_fd:
        if root_fd is None:
            if parent_identity is not None:
                _require_root(directory, parent_identity)
            yield _Payload(directory)
            return
        flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
        opened: list[int] = []
        try:
            current = root_fd
            for part in head.split("/") if head else ():
                try:
                    if parent_identity is None:
                        with suppress(FileExistsError):
                            os.mkdir(part, 0o777, dir_fd=current)
                    current = open_binary(part, flags, dir_fd=current)
                except OSError as exc:
                    raise SealedSetReplaced(
                        f"{directory} is no longer a directory of {root}: {exc}"
                    ) from exc
                opened.append(current)
            if parent_identity is not None:
                found = os.fstat(current)
                if (found.st_dev, found.st_ino) != parent_identity:
                    raise SealedSetReplaced(
                        f"{directory} is no longer the run written to"
                    )
            yield _Payload(directory, current, root_fd)
        finally:
            for descriptor in reversed(opened):
                os.close(descriptor)


def is_sealed(root: Path | str) -> bool:
    """Whether ``root`` is a sealed set (bundle or recording)."""
    return os.path.isfile(os.path.join(root, HEADER))


def read_header(root: Path | str) -> dict[str, object]:
    try:
        raw = _read_entry(Path(root) / HEADER)
    except OSError as exc:
        raise SealedSetError(f"unreadable sealed-set header: {exc}") from exc
    return parse_header_bytes(raw)


def parse_header_bytes(raw: bytes) -> dict[str, object]:
    """``raw`` as a header :func:`read_header` accepts: decoded by
    :func:`decode_header_bytes`, then :func:`validate_header`."""
    return validate_header(decode_header_bytes(raw))


def decode_header_bytes(raw: bytes) -> dict[str, object]:
    """``raw`` as one JSON object in strict UTF-8 (no byte-order mark, no
    UTF-16), the only encoding a header is read in. Raises
    :class:`SealedSetError`."""
    try:
        text = raw.decode("utf-8")
        if text.startswith("\ufeff"):
            raise ValueError("header starts with a UTF-8 byte-order mark")
        header = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise SealedSetError(f"unreadable sealed-set header: {exc}") from exc
    if not isinstance(header, dict):
        raise SealedSetError("not an openadapt-flow sealed set")
    return header


def validate_header(header: object) -> dict[str, object]:
    """``header`` if it is a header :func:`read_header` accepts, so a header
    about to be written is checked exactly as a reader will check it.
    Raises :class:`SealedSetError`."""
    if not isinstance(header, dict) or header.get("format") != FORMAT:
        raise SealedSetError("not an openadapt-flow sealed set")
    version = header.get("version")
    # Exact types first: a bool is no version, a list no kind (and no TypeError).
    if type(version) is not int or version not in (FORMAT_VERSION, 2, ENVELOPE_VERSION):
        raise SealedSetError(f"sealed-set format version {version!r} is not supported")
    kind = header.get("kind")
    if not isinstance(kind, str) or kind not in _INVENTORIES:
        raise SealedSetError("sealed-set header has no valid kind")
    if version != ENVELOPE_VERSION and (
        _V3_ONLY_FIELDS.intersection(header)
        or not (
            _LEGACY_DERIVATION_FIELDS
            if version == FORMAT_VERSION
            else _V2_WRAPPING_FIELDS
        ).issubset(header)
    ):
        raise SealedSetError(
            f"sealed-set version {version} header has the wrong fields for its version"
        )
    if version != ENVELOPE_VERSION and not _legacy_values_valid(header):
        raise SealedSetError(f"sealed-set version {version} header has invalid values")
    return header


def _legacy_values_valid(header: dict[str, object]) -> bool:
    """Whether a version 1 or 2 header's key metadata is what its opener
    accepts: scrypt with a 16-byte base64 salt and positive integer factors (v1); a
    base64 wrapped key, a key id and a 32-hex data key id (v2), and, since
    only rotating a finished set writes v2, its index and set digest."""
    if header.get("version") == FORMAT_VERSION:
        factors = [header.get(name) for name in ("kdf_n", "kdf_r", "kdf_p")]
        return (
            header.get("kdf") == "scrypt"
            and _b64_bytes(header.get("salt"), length=crypto._SALT_LEN)
            and all(type(f) is int and f > 0 for f in factors)
        )
    data_key_id = header.get("data_key_id")
    return (
        _b64_bytes(header.get("wrapped_key"))
        and isinstance(header.get("key_id"), str)
        and bool(header["key_id"])
        and isinstance(data_key_id, str)
        and len(data_key_id) == 32
        and all(char in "0123456789abcdef" for char in data_key_id)
        and _b64_bytes(header.get("index"))
        and isinstance(header.get("set_digest"), str)
        and bool(header["set_digest"])
    )


def _b64_bytes(value: object, *, length: Optional[int] = None) -> bool:
    """Whether ``value`` is strict base64 of at least one byte (exactly
    ``length`` bytes when given)."""
    if not isinstance(value, str) or not value:
        return False
    try:
        decoded = base64.b64decode(value, validate=True)
    except ValueError:  # binascii.Error
        return False
    return bool(decoded) and (length is None or len(decoded) == length)


def authenticate_header(root: Path | str) -> dict[str, object]:
    """``root``'s header, its version 3 MACs checked with a key this computer
    holds (versions 1 and 2 carry none). Raises :class:`SealedSetError`."""
    header = read_header(root)
    if header.get("version") == ENVELOPE_VERSION:
        _open_v3(header)
    return header


def header_kind(root: Path | str) -> Kind:
    return read_header(root)["kind"]  # type: ignore[return-value]


def _wrapping_aad(header: dict[str, object]) -> bytes:
    """Bind a v2 envelope to its fresh set identity and wrapping-key label."""
    names = ("format", "version", "kind", "cipher", "data_key_id", "key_id")
    return b"openadapt-flow/sealed-set/wrapped-key/v2\0" + json.dumps(
        {name: header[name] for name in names}, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


_V3_WRAP: Final[bytes] = b"openadapt.ai/sealed-set/v3/wrap\0"
_V3_PAYLOAD: Final[bytes] = b"openadapt.ai/sealed-set/v3/payload\0"
_V3_HEADER: Final[bytes] = b"openadapt.ai/sealed-set/v3/header"
_V3_BUCKET_MAC: Final[bytes] = b"openadapt.ai/sealed-set/v3/bucket-mac"
_V3_STORE: Final[bytes] = b"openadapt.ai/sealed-set/v3/store\0"
PAYLOAD: Final[str] = "tink-aes256-gcm-hkdf-1mb"
_MAC_EXCLUDED: Final[frozenset[str]] = frozenset({"mac", "bucket_mac", "set_digest"})


def _hkdf(ikm: bytes, info: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(ikm)


def _v3_wrap_info(header: dict[str, object], fpr: str) -> bytes:
    return (
        _V3_WRAP
        + str(header["set_id"]).encode()
        + str(header["kind"]).encode()
        + fpr.encode()
    )


def _mac_body(header: dict[str, object]) -> bytes:
    body = {k: v for k, v in header.items() if k not in _MAC_EXCLUDED}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


class V3Key:
    """A version 3 set's data key. Files are Tink AES-256-GCM-HKDF 1 MiB
    streams (:mod:`openadapt_flow.stream_aead`) under a payload key derived
    from the DEK and the set id, with the file's set path as associated
    data. ``bucket`` is the opened bucket, which MACs the header."""

    def __init__(self, dek: bytes, set_id: str, bucket: object = None) -> None:
        self._payload = _hkdf(dek, _V3_PAYLOAD + set_id.encode())
        self._header_key = _hkdf(dek, _V3_HEADER)
        self._store = _hkdf(dek, _V3_STORE + set_id.encode())
        self.bucket = bucket

    @property
    def store_passphrase(self) -> str:
        """The passphrase of the stores that keep their own containers inside
        this set (durable checkpoints, approvals, transition evidence). It
        comes from the set's data key, so shredding the bucket makes those
        containers unreadable too, in backups as well."""
        return base64.urlsafe_b64encode(self._store).decode("ascii")

    def seal(self, plaintext: bytes, *, aad: bytes) -> bytes:
        from openadapt_flow import stream_aead

        return crypto.SET3_FILE_MAGIC + stream_aead.encrypt(
            self._payload, plaintext, aad
        )

    def open(self, container: bytes, *, aad: bytes) -> bytes:
        from openadapt_flow import stream_aead

        if container[: len(crypto.SET3_FILE_MAGIC)] != crypto.SET3_FILE_MAGIC:
            raise SealedSetError("not a version 3 sealed-set file")
        try:
            return stream_aead.decrypt(
                self._payload, container[len(crypto.SET3_FILE_MAGIC) :], aad
            )
        except stream_aead.StreamError as exc:
            raise crypto.DecryptionError(str(exc)) from exc

    def _bucket_mac_key(self) -> Optional[bytes]:
        private = getattr(self.bucket, "private", None)
        if private is None:
            return None
        scalar = private.private_numbers().private_value.to_bytes(32, "big")
        return _hkdf(scalar, _V3_BUCKET_MAC)

    def stamp(self, header: dict[str, object]) -> None:
        """Write the header MACs (DEK and bucket key) into ``header``."""
        import hmac

        body = _mac_body(header)
        header["mac"] = hmac.new(self._header_key, body, hashlib.sha256).hexdigest()
        bucket_key = self._bucket_mac_key()
        if bucket_key is not None:
            header["bucket_mac"] = hmac.new(
                bucket_key, body, hashlib.sha256
            ).hexdigest()

    def check(self, header: dict[str, object]) -> None:
        import hmac

        body = _mac_body(header)
        want = hmac.new(self._header_key, body, hashlib.sha256).hexdigest()
        bucket_key = self._bucket_mac_key()
        bucket_want = (
            hmac.new(bucket_key, body, hashlib.sha256).hexdigest()
            if bucket_key
            else None
        )
        got, bucket_got = header.get("mac"), header.get("bucket_mac")
        if not (
            isinstance(got, str)
            and got.isascii()
            and hmac.compare_digest(got, want)
            and isinstance(bucket_got, str)
            and bucket_got.isascii()
            and bucket_want is not None
            and hmac.compare_digest(bucket_got, bucket_want)
        ):
            raise SealedSetError(
                "the encrypted set's header was changed after it was written, or "
                "was not written with its bucket key (header MAC mismatch)"
            )


def _open_v3(header: dict[str, object], *, restore: bool = False) -> V3Key:
    """Open a version 3 set: find its bucket record, unwrap the bucket key
    with a key this computer holds, unwrap the DEK, check the header MACs."""
    from openadapt_flow import key_hierarchy as kh

    if header.get("shredded"):
        raise SealedSetError(
            "this encrypted set was shredded: its bucket key was destroyed, so "
            "nobody can open it"
        )
    key_ref = header.get("key_ref")
    set_id = header.get("set_id")
    if (
        not isinstance(key_ref, dict)
        or not isinstance(set_id, str)
        or len(set_id) != 32
    ):
        raise SealedSetError("sealed-set version 3 header is malformed")
    inline = header.get("bucket_record")
    inline = inline if isinstance(inline, dict) else None
    try:
        record = kh.find_record(key_ref, inline)
        if record.get("bucket_id") != key_ref.get("bucket_id"):
            raise SealedSetError("the bucket record belongs to another set")
        # A record the header supplies proves nothing about who wrote the
        # set: only this computer's device keys or a recovery key open it.
        bucket = kh.open_bucket(record, from_header=record is inline, restore=restore)
    except kh.RecoveryRestoreRequired as exc:
        raise SealedSetRestoreRequired(str(exc)) from exc
    except kh.NoRecipientKey as exc:
        raise SealedSetKeyError(str(exc)) from exc
    except kh.KeyHierarchyError as exc:
        raise SealedSetError(str(exc)) from exc
    except RuntimeError as exc:  # the device key is locked, missing or replaced
        from openadapt_flow import at_rest

        if isinstance(exc, at_rest.LocalKeyError):
            raise SealedSetKeyError(str(exc)) from exc
        raise
    if bucket.fpr != key_ref.get("bucket_pub_fpr"):
        raise SealedSetError("the bucket record does not match the set's key reference")
    stanzas = header.get("stanzas")
    stanza = next(
        (
            s
            for s in (stanzas if isinstance(stanzas, list) else [])
            if isinstance(s, dict) and s.get("fpr") == bucket.fpr
        ),
        None,
    )
    if stanza is None:
        raise SealedSetError("the set has no data key wrapped to its bucket")
    try:
        dek = kh.hpke_open(
            bucket.private,  # type: ignore[arg-type]
            base64.b64decode(str(stanza["ct"]), validate=True),
            _v3_wrap_info(header, bucket.fpr),
        )
    except Exception as exc:  # noqa: BLE001 - wrong bucket or damaged stanza
        raise SealedSetError("the set's data key does not unwrap") from exc
    key = V3Key(dek, set_id, bucket)
    key.check(header)
    return key


def _data_key(header: dict[str, object], passphrase: Optional[str]) -> bytes:
    """Unwrapped data keys stay in memory; no fallback key resolution here."""
    if not passphrase:
        raise SealedSetKeyError("no key is configured to open this sealed set")
    try:
        if header.get("version") == 2:
            wrapped = header.get("wrapped_key")
            key_id = header.get("key_id")
            data_key_id = header.get("data_key_id")
            if (
                not isinstance(wrapped, str)
                or not isinstance(key_id, str)
                or not key_id
                or not isinstance(data_key_id, str)
                or len(data_key_id) != 32
                or any(char not in "0123456789abcdef" for char in data_key_id)
                or _LEGACY_DERIVATION_FIELDS.intersection(header)
            ):
                raise SealedSetError("sealed-set wrapping metadata is malformed")
            result = crypto.decrypt_bytes(
                base64.b64decode(wrapped, validate=True),
                passphrase,
                aad=_wrapping_aad(header),
            )
            if len(result) != 32:
                raise SealedSetError("sealed-set wrapped data key is malformed")
            return result
        salt = base64.b64decode(str(header["salt"]), validate=True)
        return crypto.derive_data_key(
            passphrase,
            salt,
            n=int(header["kdf_n"]),  # type: ignore[call-overload]
            r=int(header["kdf_r"]),  # type: ignore[call-overload]
            p=int(header["kdf_p"]),  # type: ignore[call-overload]
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise SealedSetError("sealed-set key header is malformed") from exc


def _derive(header: dict[str, object], passphrase: Optional[str]) -> Any:
    if header.get("version") == ENVELOPE_VERSION:
        return _open_v3(header)
    return crypto.SetKey(_data_key(header, passphrase))


def _open_index(
    root: Path, header: dict[str, object], key: crypto.SetKey
) -> dict[str, dict[str, str]]:
    sealed_index = header.get("index")
    if not isinstance(sealed_index, str):
        raise SealedSetError(
            f"{root} was never finalized (the recorder or sealer stopped before "
            "writing its index); refusing a partial set"
        )
    kind = str(header["kind"])
    try:
        raw = base64.b64decode(sealed_index, validate=True)
    except ValueError as exc:
        raise SealedSetError(f"sealed-set index is malformed: {exc}") from exc
    index = json.loads(key.open(raw, aad=_index_aad(kind)))
    files = index.get("files") if isinstance(index, dict) else None
    if not isinstance(files, dict) or index.get("kind") != kind:
        raise SealedSetError("sealed-set index is malformed")
    for rel, entry in files.items():
        _check_rel(rel)
        if not isinstance(entry, dict) or entry.get("codec") not in (
            "set",
            "plain",
            "external",
        ):
            raise SealedSetError(f"sealed-set index entry for {rel} is malformed")
    return files


# -- reading -----------------------------------------------------------------


class SealedSet:
    """A verified, caller-owned sealed-set snapshot.

    Keep this handle for an operation to reuse its derived key. Independent
    path-helper reads open a fresh handle; no reader or passphrase is retained
    by the module. Caller inputs and derived keys remain sensitive memory.
    """

    sealed = True

    def __init__(
        self,
        root: Path,
        kind: Kind,
        key: crypto.SetKey,
        files: dict[str, dict[str, str]],
        header: dict[str, object],
        indexed: Optional[dict[str, dict[str, str]]] = None,
    ) -> None:
        self.root = root
        self.kind: Kind = kind
        self._key = key
        self._files = files
        self._header = header
        indexed = files if indexed is None else indexed
        # The authenticated index's names, before a run's reconciliation
        # drops another store's files that are gone.
        self.indexed = frozenset(indexed)
        # Those dropped entries: a writer reopened on this set keeps them in
        # the index it seals, so no later write erases that they were here.
        self._gone = {rel: e for rel, e in indexed.items() if rel not in files}
        # The hash of the header bytes :meth:`open` read (set there).
        self._header_revision = ""

    @property
    def set_digest(self) -> str:
        return _sha256(_canonical(self._files))

    @classmethod
    def open(
        cls,
        root: Path | str,
        key: Optional[str] = None,
        *,
        expect: Optional[Kind] = None,
        locked: bool = False,
        root_fd: Optional[int] = None,
    ) -> "SealedSet":
        """Open and verify ``root``. What an interrupted commit left (a
        prior header kept beside the header, a spare, marker or staging
        file) is first recovered in one step (:func:`_recover_interrupted`),
        before the set is checked to be finalized, under the set's mutation
        lock (taken
        here only then, and never when the caller holds it, ``locked``),
        and the set is opened again. With ``root_fd`` (an open handle on
        ``root`` the caller pinned) the header is read, the files listed
        and every recovery made through it alone, never by a path."""
        base = Path(root)
        try:
            if root_fd is None:
                raw = _read_entry(base / HEADER)
            else:
                raw = _read_entry(Path(HEADER), dir_fd=root_fd)
        except OSError as exc:
            raise SealedSetError(f"unreadable sealed-set header: {exc}") from exc
        present = _disk_files(base, root_fd)
        if any(_leftover(rel) for rel in present):
            if not locked:
                with mutation_lock(base):
                    return cls.open(
                        root, key, expect=expect, locked=True, root_fd=root_fd
                    )
            _recover_interrupted(
                base,
                present,
                root_fd,
                lambda kind: _require_passphrase(base, kind, key),
            )
            left = [rel for rel in _disk_files(base, root_fd) if _leftover(rel)]
            if left:  # never opened again on what recovery could not finish
                raise SealedSetError(
                    f"{base} still holds what an interrupted write left: "
                    + ", ".join(left)
                )
            return cls.open(root, key, expect=expect, locked=True, root_fd=root_fd)
        header = parse_header_bytes(raw)
        kind: Kind = header["kind"]  # type: ignore[assignment]
        if expect is not None and kind != expect:
            raise SealedSetError(f"{base} is a sealed {kind}, not a {expect}")
        passphrase = _require_passphrase(base, kind, key)
        set_key = _derive(header, passphrase)
        indexed = _open_index(base, header, set_key)
        files = indexed
        if kind == "run":
            files = _reconcile_run_files(base, indexed, present, root_fd, set_key)
        expected = sorted(_physical(rel, e["codec"]) for rel, e in files.items())  # type: ignore[arg-type]
        if present != expected:
            added = sorted(set(present) - set(expected))
            dropped = sorted(set(expected) - set(present))
            detail = []
            if added:
                detail.append("not in the sealed index: " + ", ".join(added))
            if dropped:
                detail.append("missing: " + ", ".join(dropped))
            raise SealedSetError(
                f"{base} does not match its sealed index ({'; '.join(detail)})"
            )
        opened = cls(base, kind, set_key, files, header, indexed)
        # The revision of the very header bytes this set was opened from.
        opened._header_revision = _sha256(raw)
        return opened

    def is_file(self, rel: str) -> bool:
        return rel in self._files

    def recorded(self, rel: str) -> bool:
        """Whether the authenticated index lists ``rel``, present or not."""
        return rel in self._files or rel in self.indexed

    def codec(self, rel: str) -> Codec:
        entry = self._files.get(rel)
        if entry is None:
            raise FileNotFoundError(f"{rel} is not in sealed set {self.root}")
        return entry["codec"]  # type: ignore[return-value]

    def is_dir(self, rel: str) -> bool:
        prefix = rel.rstrip("/") + "/"
        return any(name.startswith(prefix) for name in self._files)

    def files(self, prefix: str = "") -> list[str]:
        return sorted(rel for rel in self._files if rel.startswith(prefix))

    def read_bytes(self, rel: str) -> bytes:
        entry = self._files.get(rel)
        if entry is None:
            raise FileNotFoundError(f"{rel} is not in sealed set {self.root}")
        raw = _read_entry(self.root / _physical(rel, entry["codec"]))  # type: ignore[arg-type]
        if _sha256(raw) != entry["sha256"]:
            raise SealedSetError(
                f"{rel} in {self.root} was changed after sealing (hash mismatch)"
            )
        if entry["codec"] != "set":
            # Structural plaintext, or ciphertext another keyed store owns
            # (durable checkpoints): returned as stored, hash-checked above.
            return raw
        return self._key.open(raw, aad=_file_aad(self.kind, rel))

    def verify_all(self) -> None:
        """Hash-check and decrypt every file once."""
        for rel in self._files:
            self.read_bytes(rel)


def _is_lock_file(rel: str) -> bool:
    """A run's structural lock file (``*.lock``): empty, never data."""
    entry = classify("run", rel)
    return (
        entry is not None
        and entry.classification == "structural"
        and rel.rsplit("/", 1)[-1].endswith(".lock")
    )


def _adoptable(kind: str, rel: str, raw: bytes) -> Optional[Codec]:
    """How a file another component wrote directly, read once as ``raw``
    (the bytes that are then hashed), may join a run set: ``plain`` for a
    structural file the inventory names, ``external`` for ciphertext of
    another keyed store, ``None`` for plaintext (refused)."""
    if _leftover(rel):
        # A spare or staging file of an interrupted write: never a file of
        # the set, whatever it holds.
        raise SealedSetError(f"{rel} was left by an interrupted write; not adopted")
    entry = classify(kind, rel)  # type: ignore[arg-type]
    if entry is not None and entry.classification in ("structural", "export"):
        return "plain"
    if crypto.is_encrypted(raw):
        return "external"
    return None


def _own_sealed(key: Optional[Any], physical: str, raw: bytes) -> Optional[str]:
    """The run file ``physical`` is, when its bytes authenticate under the
    run's own ``key`` at that file's path; None otherwise."""
    if key is None or not physical.endswith(SEALED_SUFFIX) or _leftover(physical):
        return None
    rel = physical.removesuffix(SEALED_SUFFIX)
    try:
        key.open(raw, aad=_file_aad("run", _check_rel(rel)))
    except (crypto.CryptoError, SealedSetError, ValueError):
        return None
    return rel


def _reconcile_run_files(
    root: Path,
    files: dict[str, dict[str, str]],
    present: list[str],
    root_fd: Optional[int] = None,
    key: Optional[Any] = None,
) -> dict[str, dict[str, str]]:
    """A run directory keeps changing after its index was sealed: the durable
    store adds, replaces and removes its own encrypted checkpoints, approvals
    and locks between legs of a run. Accept exactly those changes; any file
    the run's own writer sealed must still be present, and any other new file
    must be ciphertext or a structural lock, never plaintext. A new file
    that authenticates under the run's own ``key`` at its own path is one a
    leg cut off before finalizing sealed: it is that file of the run, never
    another store's ciphertext under its physical name. With ``root_fd``
    each file is read through that open handle on ``root``."""

    def at(rel: str) -> Path:
        return Path(rel) if root_fd is not None else root / rel

    out = dict(files)
    sealed_physical = {
        _physical(rel, e["codec"]): rel  # type: ignore[arg-type]
        for rel, e in files.items()
    }
    present_set = set(present)
    for physical, rel in sealed_physical.items():
        if physical not in present_set and files[rel]["codec"] != "set":
            del out[rel]
    for rel in present:
        if rel in sealed_physical:
            continue
        raw = _read_entry(at(rel), dir_fd=root_fd)
        own = _own_sealed(key, rel, raw)
        if own is not None and own not in out:
            out[own] = {"codec": "set", "sha256": _sha256(raw)}
            continue
        codec = _adoptable("run", rel, raw)
        if codec is None:
            raise SealedSetError(
                f"{root} holds {rel} in plaintext, outside its sealed index"
            )
        out[rel] = {"codec": codec, "sha256": _sha256(raw)}
    for rel, entry in out.items():
        if entry["codec"] != "set":
            owned = at(rel)
            if _is_at(os.fspath(owned), root_fd, stat.S_ISREG, follow=True):
                # Owned and authenticated by its own store; track its bytes.
                raw = _read_entry(owned, dir_fd=root_fd)
                if entry["codec"] == "external" and not crypto.is_encrypted(raw):
                    raise SealedSetError(
                        f"{root} holds {rel} in plaintext where its sealed index "
                        "records another store's ciphertext"
                    )
                entry["sha256"] = _sha256(raw)
    return out


# -- writing -----------------------------------------------------------------


def _explicit_passphrase(passphrase: Optional[str]) -> bool:
    """Whether ``passphrase`` is a configured key rather than this computer's
    local one (which the key hierarchy replaces for new sets)."""
    if not passphrase:
        return False
    from openadapt_flow import at_rest

    return at_rest.explicit_key() or passphrase != at_rest.existing_key()


def _new_v3(
    kind: str, passphrase: Optional[str]
) -> Optional[tuple[dict[str, object], V3Key]]:
    """A version 3 header for a new set and its key; None for a configured
    passphrase outside organization mode (the version 1 header Flow always
    wrote: explicit keys still win, deprecated)."""
    from openadapt_flow import key_hierarchy as kh

    try:
        policy = kh.load_policy()
        if _explicit_passphrase(passphrase) and policy.mode != "org":
            return None
        bucket = kh.new_bucket(kind, policy)
    except kh.KeyHierarchyError as exc:
        raise SealedSetError(f"Not writing an encrypted {kind}: {exc}") from exc
    set_id = secrets.token_hex(16)
    dek = secrets.token_bytes(32)
    header: dict[str, object] = {
        "format": FORMAT,
        "version": ENVELOPE_VERSION,
        "set_id": set_id,
        "kind": kind,
        "cipher": "AES-256-GCM",
        "payload": PAYLOAD,
        "key_ref": bucket.key_ref(),
        # Authenticated by the header MACs: shredding deletes the archive
        # copy from this archive, whatever the policy says by then.
        "records": policy.records,
    }
    if policy.records == "archive":
        header["key_archive"] = policy.key_archive
    header["stanzas"] = [
        {
            "type": kh.STANZA_TYPE,
            "fpr": bucket.fpr,
            "ct": base64.b64encode(
                kh.hpke_seal(bucket.public, dek, _v3_wrap_info(header, bucket.fpr))
            ).decode("ascii"),
        }
    ]
    if policy.records == "inline":
        header["bucket_record"] = bucket.record
    return header, V3Key(dek, set_id, bucket)


def new_artifact_key(
    explicit: Optional[str] | object, artifact: str, path: Path | str
) -> Optional[str]:
    """The key for a new recording a library entry point writes: the
    caller's key; under :data:`at_rest.POLICY`, the policy's (None, plaintext,
    only under the recorded opt-out); an explicit ``None`` is plaintext through
    :func:`at_rest.plaintext_by_caller` (refused in strict mode, else
    recorded)."""
    from openadapt_flow import at_rest

    if explicit is at_rest.POLICY:
        return recording_key() if at_rest.seal_new(artifact, path) else None
    if not explicit:
        at_rest.plaintext_by_caller(artifact, path)
        return None
    return str(explicit)


def preflight_new(kind: str, passphrase: Optional[str]) -> None:
    """Refuse, before a capture starts, a new set :func:`_new_v3` would
    refuse at sealing time (organization recipients, archive and backlog,
    hardware key). Makes no record."""
    from openadapt_flow import key_hierarchy as kh

    try:
        policy = kh.load_policy()
        if _explicit_passphrase(passphrase) and policy.mode != "org":
            return
        kh.preflight(policy)
    except kh.KeyHierarchyError as exc:
        raise SealedSetError(f"Not recording an encrypted {kind}: {exc}") from exc


class SealedSetWriter:
    """Write a sealed set file by file, ciphertext only, then finalize it.

    A new set writes its header (salt and parameters, no index) first, so a
    crash leaves a directory that :meth:`SealedSet.open` refuses as unfinished
    instead of a readable partial recording. ``resume=True`` reopens a
    finalized set (verifying it) to add or replace files; :meth:`finalize`
    then re-verifies every file this writer did not write. With
    ``root_identity`` (the device and inode of the set the caller holds) the
    directory is checked to be that set inside the mutation lock, before
    anything is read or written, and must already be sealed: a directory
    put at its name (an empty one included) refuses
    (:class:`SealedSetReplaced`) and is never given a header.
    """

    _header: dict[str, object]
    _key: crypto.SetKey

    def __init__(
        self,
        root: Path | str,
        kind: Kind,
        passphrase: Optional[str],
        *,
        resume: bool = False,
        root_identity: Optional[tuple[int, int]] = None,
    ) -> None:
        self.root = Path(root)
        self.kind: Kind = kind
        self.registry_key: Optional[str] = None  # set by register_writer
        self._codecs: dict[str, Codec] = {}
        self._indexed: frozenset[str] = frozenset()
        self._gone: dict[str, dict[str, str]] = {}
        self._new = False
        self._hashes: dict[str, str] = {}
        self._lines: dict[str, list[bytes]] = {}
        self._lock = threading.RLock()
        # The prior header :meth:`_write_header` keeps beside the header
        # while a pinned commit replaces it (None once removed or put back).
        self._header_spare: Optional[str] = None
        if root_identity is None:
            self.root.mkdir(parents=True, exist_ok=True)
        with _pinned_lock(self.root, root_identity):
            if root_identity is not None:
                _require_root(self.root, root_identity)
                if not is_sealed(self.root):
                    raise SealedSetReplaced(
                        f"{self.root} is no longer the sealed set written to"
                    )
            self._initialize(passphrase, resume=resume, root_identity=root_identity)

    def _initialize(
        self,
        passphrase: Optional[str],
        *,
        resume: bool,
        root_identity: Optional[tuple[int, int]] = None,
    ) -> None:
        """Open the set (``resume``) or make it. With ``root_identity`` the
        set must be sealed, its header found through a handle on the
        directory pinned (:func:`_require_header`), and the header read is
        that directory's (checked by name again once read): a directory put
        at its name (an empty one included) is never given a header
        (:class:`SealedSetReplaced`). The set is then opened, and anything
        an interrupted write left recovered, through a handle on the
        directory pinned alone (:func:`_pinned_root`), never by its name: a
        directory put at it meanwhile (another writer's run, its live
        spares and staging files in it) is never read or changed."""
        kind = self.kind
        if root_identity is not None:
            _require_header(self.root, root_identity)
        with _pinned_root(self.root, root_identity) as root_fd:
            if resume and self._resume_pinned(passphrase, root_fd):
                _require_root(self.root, root_identity)
                return
        if root_identity is not None:
            raise SealedSetReplaced(
                f"{self.root} is no longer the sealed set written to"
            )
        if is_sealed(self.root):
            raise SealedSetError(f"{self.root} is already a sealed set")
        self.root.mkdir(parents=True, exist_ok=True)
        created = _new_v3(kind, passphrase)
        if created is not None:
            self._header, self._key = created[0], created[1]  # type: ignore[assignment]
            self._new = True
            self._write_header()
            return
        if not passphrase:
            raise SealedSetKeyError(missing_key_message(self.root, kind))
        salt = crypto.SetKey.new_salt()
        self._header = {
            "format": FORMAT,
            "version": FORMAT_VERSION,
            "kind": kind,
            "cipher": "AES-256-GCM",
            "kdf": "scrypt",
            **crypto.kdf_parameters(),
            "salt": base64.b64encode(salt).decode("ascii"),
        }
        self._key = _derive(self._header, passphrase)
        self._write_header()

    def _resume_pinned(self, passphrase: Optional[str], root_fd: Optional[int]) -> bool:
        """Reopen the set to carry it on (:meth:`_initialize`), through
        ``root_fd`` when given; False when it is no sealed set."""
        if root_fd is None:
            sealed = is_sealed(self.root)
        else:
            sealed = _is_at(HEADER, root_fd, stat.S_ISREG, follow=True)
        if not sealed:
            return False
        if self._resume_unfinished(root_fd, passphrase):
            return True
        opened = SealedSet.open(
            self.root, passphrase, expect=self.kind, locked=True, root_fd=root_fd
        )
        self._header = dict(opened._header)
        self._key = opened._key
        self._header_revision = opened._header_revision
        self._indexed = opened.indexed
        self._gone = dict(opened._gone)
        for rel, entry in opened._files.items():
            self._codecs[rel] = entry["codec"]  # type: ignore[assignment]
            self._hashes[rel] = entry["sha256"]
        return True

    def _resume_unfinished(
        self, root_fd: Optional[int] = None, passphrase: Optional[str] = None
    ) -> bool:
        """Reopen a version 3 run whose writer stopped before finalizing it
        (a leg cut off mid-run: a crash, or a process killed during an
        unknown delivery), so a durable resume can carry it on. The header is
        authenticated first. Each file the earlier leg sealed is adopted only
        if it authenticates under this set's key at its own path; a
        structural file the inventory names and another store's ciphertext
        are adopted as on open. Anything else refuses. False for a finalized
        set (the ordinary path) or any other kind. What an interrupted
        commit left is recovered first, as on open
        (:func:`_recover_interrupted`): a commit whose index is whole stands
        (and the set is finalized), any other is undone. With ``root_fd``
        every file is read, and every leftover recovered, through it
        alone."""

        def at(rel: str) -> Path:
            return Path(rel) if root_fd is not None else self.root / rel

        present = _disk_files(self.root, root_fd)
        if any(_leftover(rel) for rel in present):
            _recover_interrupted(
                self.root,
                present,
                root_fd,
                lambda kind: _require_passphrase(self.root, kind, passphrase),
            )
        try:
            raw_header = _read_entry(at(HEADER), dir_fd=root_fd)
        except OSError as exc:
            raise SealedSetError(f"unreadable sealed-set header: {exc}") from exc
        header = parse_header_bytes(raw_header)
        if (
            self.kind != "run"
            or header.get("kind") != "run"
            or header.get("version") != ENVELOPE_VERSION
            or isinstance(header.get("index"), str)
        ):
            return False
        key = _open_v3(header)
        files: dict[str, Codec] = {}
        hashes: dict[str, str] = {}
        for physical in _disk_files(self.root, root_fd):
            raw = _read_entry(at(physical), dir_fd=root_fd)
            if physical.endswith(SEALED_SUFFIX) and raw.startswith(
                crypto.SET3_FILE_MAGIC
            ):
                rel = _check_rel(physical[: -len(SEALED_SUFFIX)])
                try:
                    key.open(raw, aad=_file_aad("run", rel))
                except (crypto.CryptoError, SealedSetError) as exc:
                    raise SealedSetError(
                        f"{self.root} was not finalized, and {physical} does not "
                        "authenticate under its key; refusing to carry it on"
                    ) from exc
                files[rel] = "set"
            else:
                codec = _adoptable("run", physical, raw)
                if codec is None:
                    raise SealedSetError(
                        f"{self.root} holds {physical} in plaintext, outside its "
                        "sealed writer"
                    )
                files[physical] = codec
                rel = physical
            hashes[rel] = _sha256(raw)
        self._header = dict(header)
        self._key = key  # type: ignore[assignment]
        self._header_revision = _sha256(raw_header)
        self._codecs.update(files)
        self._hashes.update(hashes)
        return True

    def _write_header(
        self,
        root_identity: Optional[tuple[int, int]] = None,
        payload: Optional[_Payload] = None,
    ) -> None:
        """Write the header; with ``root_identity`` through a handle on the
        set's directory checked to be that directory (:func:`_pinned_root`),
        never by its name again. Right before its bytes are written the set
        is checked by name against ``root_identity``, and a pinned
        ``payload``'s directory against its handle (:func:`_require_pinned`):
        a run renamed away, or a bundle's run moved out and another put at
        its name, refuses (:class:`SealedSetReplaced`). Both are checked
        again once the header is on disk: one moved in between puts the
        prior header back through the handle before it refuses, so no index
        naming a file no longer at its path stays published.

        Pinned, the prior header is kept on disk beside the header (a hard
        link, or a copy where there are none) before it is replaced, and
        removed only once both checks pass: a failed check, or anything
        raised once it is kept, renames it back over the header (no new
        disk block, so a full disk never strands the new index), and a
        process cut off in between leaves it for the next open to put back
        (:func:`_restore_header_spare`). One that can't be put back stays
        (``_header_spare``): the commit is undone on disk by that open."""
        if isinstance(self._key, V3Key):
            self._key.stamp(self._header)
        raw = json.dumps(self._header, indent=2, sort_keys=True).encode("utf-8")
        with _pinned_root(self.root, root_identity) as handle:
            _require_root(self.root, root_identity)
            _require_pinned(payload)
            if handle is None or payload is None or payload.fd is None:
                _atomic_write(self.root / HEADER, raw, dir_fd=handle)
            else:
                self._replace_header_kept(raw, root_identity, payload, handle)
        self._header_revision = _sha256(raw)

    def _replace_header_kept(
        self,
        raw: bytes,
        root_identity: Optional[tuple[int, int]],
        payload: _Payload,
        handle: int,
    ) -> None:
        """:meth:`_write_header` through ``handle`` with the prior header
        kept on disk until the commit is whole."""
        prior = _read_entry(Path(HEADER), dir_fd=handle)
        spare = f".{HEADER}.{secrets.token_hex(6)}.rollback"
        _keep_spare(self.root / HEADER, self.root / spare, handle)
        self._header_spare = spare
        try:
            _atomic_write(self.root / HEADER, raw, dir_fd=handle)
            _require_root(self.root, root_identity)
            _require_pinned(payload)
            try:
                os.unlink(spare, dir_fd=handle)
            except OSError as exc:
                # Left there, the next open would undo a commit reported
                # done: refused instead, the prior header put back.
                raise SealedSetError(
                    f"{self.root}: the prior header can't be removed: {exc}"
                ) from exc
            self._header_spare = None
        except BaseException:
            self._header = parse_header_bytes(prior)
            with suppress(OSError):
                _put_back(spare, HEADER, handle)
                self._header_spare = None
            raise

    @contextmanager
    def _mutation(
        self, root_identity: Optional[tuple[int, int]] = None
    ) -> Iterator[None]:
        with self._lock, _pinned_lock(self.root, root_identity):
            _require_root(self.root, root_identity)
            try:
                current = _sha256(_read_entry(self.root / HEADER))
            except OSError as exc:
                raise SealedSetError(
                    "sealed-set header disappeared under writer"
                ) from exc
            if current != self._header_revision:
                raise SealedSetError(
                    "sealed-set header changed under writer; reopen before writing"
                )
            yield

    def _classified(self, rel: str) -> FileKind:
        rel = _check_rel(rel)
        entry = classify(self.kind, rel)
        if entry is None:
            raise SealedSetError(
                f"refusing to seal {rel}: it is not a known {self.kind} file, so "
                "Flow cannot say whether it holds patient data"
            )
        return entry

    def write(
        self,
        rel: str,
        data: bytes,
        *,
        before_write: Optional[Callable[[], None]] = None,
        overwrite: bool = True,
        expected: Optional[bytes] = None,
        root_identity: Optional[tuple[int, int]] = None,
        parent_identity: Optional[tuple[int, int]] = None,
    ) -> bool:
        """Seal ``data`` as ``rel``; a structural file stays plaintext.
        ``before_write`` runs inside the set's mutation lock, right before
        the bytes are written; when it raises, nothing is. With
        ``overwrite=False`` a file the set already holds, or one already on
        disk at its name, is kept (False); with ``expected`` only a file
        holding exactly those bytes is replaced (False otherwise); both
        checked in the same hold (:meth:`_keeps_existing`). With
        ``root_identity`` the set's directory must still be the one with
        that device and inode (:class:`SealedSetReplaced`), and the bytes
        are written through handles on it (and on ``rel``'s directory,
        checked against ``parent_identity`` when given), never by a path
        (:func:`_pinned_payload`)."""
        entry = self._classified(rel)
        undo: Optional[Callable[[], None]] = None
        with ExitStack() as held:
            try:
                with self._mutation(root_identity):
                    if self._keeps_existing(rel, entry, overwrite, expected):
                        return False
                    if before_write is not None:
                        before_write()
                    with _pinned_payload(
                        self.root, rel, root_identity, parent_identity
                    ) as payload:
                        undo = self._write_pinned(rel, data, entry, payload, held)
            except BaseException:
                # Written and checked, but refused on the way out (the set's
                # directory moved before its lock let go: ``run_replaced``):
                # undone too, so finalizing never publishes the bytes refused.
                if undo is not None:
                    undo()
                raise
        return True

    def _write_pinned(
        self,
        rel: str,
        data: bytes,
        entry: FileKind,
        payload: _Payload,
        held: ExitStack,
    ) -> Callable[[], None]:
        """:meth:`write` once its directory is pinned (``payload``); gives
        what undoes it, for a write refused after it returns (its handle
        kept open in ``held``). Its
        directory is checked still at its name once written: a run moved
        meanwhile refuses (:class:`SealedSetReplaced`), never a save
        reported done that its set's index can't find, and what was written
        is undone in the run pinned (the bytes it replaced, read through
        its handle first, written back; a new file removed) and this
        writer's codecs and hashes put back, so a run moved back before
        this writer finalizes never publishes the bytes refused. Nothing
        is left beside the file for it: a process cut off meanwhile leaves
        an unfinalized set as any write does."""
        codecs, hashes = dict(self._codecs), dict(self._hashes)
        if payload.fd is None:
            self._write_locked(rel, data, entry, payload)
            _require_pinned(payload)

            def forget() -> None:
                # No handle: nothing is touched by name; finalizing refuses
                # the bytes no longer recorded.
                self._codecs, self._hashes = codecs, hashes

            return forget
        _require_pinned(payload)
        fd = payload.fd
        old = codecs.get(rel)
        original = None if old is None else self.root / _physical(rel, old)
        prior = (
            None if original is None else _read_entry(Path(original.name), dir_fd=fd)
        )
        written = self.root / _physical(rel, self._codec_for(entry))
        self._write_locked(rel, data, entry, payload)

        def undo(directory: int) -> None:
            self._codecs, self._hashes = codecs, hashes
            if original is None or written != original:
                with suppress(FileNotFoundError):
                    os.unlink(written.name, dir_fd=directory)
            if original is not None and prior is not None:
                _atomic_write(original, prior, dir_fd=directory)

        try:
            _require_pinned(payload)
        except SealedSetReplaced:
            undo(fd)
            raise
        kept = os.dup(fd)
        held.callback(os.close, kept)
        return lambda: undo(kept)

    def _spare_for(
        self, rel: str, entry: FileKind, payload: _Payload
    ) -> tuple[Optional[Path], Path, Path]:
        """Where ``rel`` is (``original``, None for a file the set does not
        hold) and will be written (``written``), and its spare beside it,
        made in ``payload``'s directory: a link to (or copy of) the file it
        replaces (:func:`_keep_spare`), or a new-entry marker
        (:data:`_NEW_ENTRY`)."""
        fd = payload.fd
        old = self._codecs.get(rel)
        original = None if old is None else self.root / _physical(rel, old)
        written = self.root / _physical(rel, self._codec_for(entry))
        beside = written if original is None else original
        spare = beside.with_name(f".{beside.name}.{secrets.token_hex(6)}.rollback")
        if original is not None:
            _keep_spare(original, spare, fd)
        else:
            if fd is None:
                spare.parent.mkdir(parents=True, exist_ok=True)
            _write_new_private(spare, _NEW_ENTRY, fd)
        return original, written, spare

    def _keeps_existing(
        self, rel: str, entry: FileKind, overwrite: bool, expected: Optional[bytes]
    ) -> bool:
        """Whether a write of ``rel`` must keep what is there (inside the
        mutation lock). A file the set holds is kept with ``overwrite=False``
        or when it no longer holds ``expected``; a name the set does not
        hold is written only once nothing is on disk at it (another writer
        resumed on this set wrote it first, or, on a case-insensitive disk,
        it is another case of a file the set holds): kept with
        ``overwrite=False``, refused (:class:`SealedSetError`) otherwise,
        never written over or removed."""
        if rel in self._codecs:
            if not overwrite:
                return True
            return expected is not None and self.read_bytes(rel) != expected
        if expected is not None:
            return True  # nothing there to hold the bytes expected
        codecs: tuple[Codec, ...] = (
            ("set", "plain") if not overwrite else (self._codec_for(entry),)
        )
        for codec in codecs:
            physical = _physical(rel, codec)
            if os.path.lexists(self.root / physical):
                if not overwrite:
                    return True
                raise SealedSetError(
                    f"refusing to write {rel} in {self.root}: {physical} is "
                    "already on disk outside this writer (another writer's, or "
                    "another case of a file the set holds)"
                )
        return False

    def _write_locked(
        self,
        rel: str,
        data: bytes,
        entry: FileKind,
        payload: Optional[_Payload] = None,
    ) -> None:
        """Write ``rel`` (inside the mutation lock); with a pinned
        ``payload`` only by name in its directory handle, once that
        directory is checked to be still at its name in the set
        (:func:`_require_pinned`): a run of a bundle moved away refuses
        before a byte is written, never written where the index can't find
        it."""
        old = self._codecs.get(rel)
        codec = self._codec_for(entry)
        blob = (
            data
            if codec == "plain"
            else self._key.seal(data, aad=_file_aad(self.kind, rel))
        )
        fd = None if payload is None else payload.fd
        _require_pinned(payload)
        if old is not None and old != codec:
            os.unlink(_in(self.root / _physical(rel, old), fd), dir_fd=fd)
        _atomic_write(self.root / _physical(rel, codec), blob, dir_fd=fd)
        self._codecs[rel] = codec
        self._hashes[rel] = _sha256(blob)

    def commit(
        self,
        rel: str,
        data: bytes,
        *,
        before_commit: Optional[Callable[[], None]] = None,
        overwrite: bool = True,
        expected: Optional[bytes] = None,
        root_identity: Optional[tuple[int, int]] = None,
        parent_identity: Optional[tuple[int, int]] = None,
    ) -> Optional[str]:
        """Write ``rel`` and finalize the set in one mutation-lock hold,
        whole or not at all: ``before_commit`` runs first, inside the lock
        (when it raises nothing is written); the file ``rel`` replaces is
        kept under a second name until the new index is written
        (:func:`_keep_spare`), and a file the set did not hold gets a
        new-entry marker there instead (:data:`_NEW_ENTRY`). When the write
        or the index fails (``ENOSPC``, an interrupt) before the index is
        on disk, the spare is renamed back (the new file removed), so the
        index on disk always authenticates the bytes beside it and a retry
        starts from the set as it was; a rollback that can't finish leaves
        the spare, never removed. Once the index is on disk the new file
        stays, whatever is raised after. A process cut off in between leaves
        the spare or marker, which the next open or writer recovers
        (:func:`_recover_leftovers`). ``overwrite``, ``expected`` and
        ``root_identity`` are checked in the same hold as in :meth:`write`
        (None when a file is kept); ``root_identity`` again right before the
        index is written. With ``root_identity`` every byte (the spare or
        marker, the file, a rollback) goes through handles on the set's
        directory and ``rel``'s (checked against ``parent_identity`` when
        given, :func:`_pinned_payload`), never by a path: a run renamed away
        and another put at its name is never written into, and a write
        refused for it (:class:`SealedSetReplaced`, checked by name again
        before the index) is rolled back in the run pinned."""
        entry = self._classified(rel)
        with self._mutation(root_identity):
            if self._keeps_existing(rel, entry, overwrite, expected):
                return None
            if before_commit is not None:
                before_commit()
            with _pinned_payload(
                self.root, rel, root_identity, parent_identity
            ) as payload:
                return self._commit_locked(rel, data, entry, payload, root_identity)

    def _commit_locked(
        self,
        rel: str,
        data: bytes,
        entry: FileKind,
        payload: _Payload,
        root_identity: Optional[tuple[int, int]],
    ) -> str:
        """:meth:`commit` once its directory is pinned (``payload``)."""
        fd = payload.fd
        codecs, hashes = dict(self._codecs), dict(self._hashes)
        original, written, spare = self._spare_for(rel, entry, payload)
        revision, settled = self._header_revision, False
        try:
            self._write_locked(rel, data, entry, payload)
            digest = self._finalize_locked(
                transient=frozenset((spare.relative_to(self.root).as_posix(),)),
                root_identity=root_identity,
                payload=payload,
            )
            settled = True
            return digest
        except SealedSetReplaced:
            if fd is None:
                # No handle: nothing at its name is touched; the run's own
                # next open recovers the spare.
                raise
            self._roll_back(payload, written, original, spare, codecs, hashes)
            # A prior header that could not be put back is still kept: the
            # next open puts it back and recovers the marker against it.
            settled = self._header_spare is None
            raise
        except BaseException:
            if self._header_spare is not None:
                # The new index is on disk beside the prior header kept,
                # which the next open puts back: the file is rolled back
                # here, and its spare or marker kept for that open.
                self._roll_back(payload, written, original, spare, codecs, hashes)
                raise
            published = self._index_published(revision, payload.root_fd)
            if published is None:
                raise  # the header can't be read: everything stays
            if published:
                settled = True  # the new file is the one indexed
                raise
            self._roll_back(payload, written, original, spare, codecs, hashes)
            settled = True
            raise
        finally:
            if settled:
                with suppress(FileNotFoundError):
                    os.unlink(payload.name(spare), dir_fd=fd)

    def _roll_back(
        self,
        payload: _Payload,
        written: Path,
        original: Optional[Path],
        spare: Path,
        codecs: dict[str, Codec],
        hashes: dict[str, str],
    ) -> None:
        """Undo a commit whose index was never written, in the directory
        ``payload`` pinned: the new file removed, the spare renamed back."""
        fd = payload.fd
        self._codecs, self._hashes = codecs, hashes
        if original is None or written != original:
            with suppress(FileNotFoundError):
                os.unlink(payload.name(written), dir_fd=fd)
        if original is not None:
            _put_back(payload.name(spare), payload.name(original), fd)

    def _index_published(
        self, revision: str, root_fd: Optional[int] = None
    ) -> Optional[bool]:
        """Whether the header on disk (through ``root_fd``, the set's pinned
        directory, when given) is no longer the one this writer read
        (``revision``): the index :meth:`commit` wrote is published, and
        this writer now holds it. None when the header can't be read."""
        try:
            if root_fd is None:
                current = _sha256(_read_entry(self.root / HEADER))
            else:
                current = _sha256(_read_entry(Path(HEADER), dir_fd=root_fd))
        except OSError:
            return None
        if current == revision:
            return False
        self._header_revision = current
        self._indexed = frozenset({**self._gone, **self._codecs})
        return True

    @staticmethod
    def _codec_for(entry: FileKind) -> Codec:
        return "plain" if entry.classification in ("structural", "export") else "set"

    def append_line(self, rel: str, line: str) -> None:
        """Append one line to a sealed line log.

        The log is kept in memory and the whole file is resealed on each
        append, so the file on disk is always one complete ciphertext.
        """
        with self._lock:
            lines = self._lines.get(rel)
            if lines is None:
                lines = []
                if rel in self._codecs:
                    lines = self.read_bytes(rel).splitlines(keepends=True)
                self._lines[rel] = lines
            lines.append(line.rstrip("\n").encode("utf-8") + b"\n")
            self.write(rel, b"".join(lines))

    def unlink(self, rel: str, *, missing_ok: bool = False) -> None:
        with self._mutation():
            codec = self._codecs.pop(rel, None)
            self._hashes.pop(rel, None)
            self._lines.pop(rel, None)
            if codec is None:
                if missing_ok:
                    return
                raise FileNotFoundError(f"{rel} is not in {self.root}")
            os.unlink(self.root / _physical(rel, codec))

    def read_bytes(self, rel: str) -> bytes:
        """Decrypt a file in this set (for read-modify-write)."""
        with self._lock:
            codec = self._codecs.get(rel)
            if codec is None:
                raise FileNotFoundError(f"{rel} is not in {self.root}")
            raw = _read_entry(self.root / _physical(rel, codec))
            if _sha256(raw) != self._hashes[rel]:
                raise SealedSetError(f"{rel} in {self.root} changed under the writer")
        if codec != "set":
            return raw
        return self._key.open(raw, aad=_file_aad(self.kind, rel))

    def is_file(self, rel: str) -> bool:
        return rel in self._codecs

    def recorded(self, rel: str) -> bool:
        """Whether this writer holds ``rel``, or the finished set's
        authenticated index it reopened listed it."""
        return rel in self._codecs or rel in self._indexed

    def is_dir(self, rel: str) -> bool:
        prefix = rel.rstrip("/") + "/"
        return any(name.startswith(prefix) for name in self._codecs)

    def files(self, prefix: str = "") -> list[str]:
        return sorted(rel for rel in self._codecs if rel.startswith(prefix))

    def _adopt_external(self) -> None:
        sealed_physical = {
            _physical(rel, c) for rel, c in self._codecs.items() if c == "set"
        }
        for rel in list(self._codecs):
            if self._codecs[rel] != "set" and not (self.root / rel).is_file():
                # A lock or checkpoint its owner removed; a checkpoint the
                # reopened index listed stays listed, like those gone at
                # reopen. A removed lock file held nothing: it leaves the index.
                if rel in self._indexed and not _is_lock_file(rel):
                    self._gone[rel] = {
                        "codec": self._codecs[rel],
                        "sha256": self._hashes[rel],
                    }
                del self._codecs[rel]
                self._hashes.pop(rel, None)
        for rel in [r for r in self._gone if _is_lock_file(r)]:
            del self._gone[rel]  # one the reopened index listed, gone since
        for rel in _disk_files(self.root):
            if rel in sealed_physical:
                continue
            raw = _read_entry(self.root / rel)  # one read: classified, hashed
            codec = _adoptable(self.kind, rel, raw)
            if codec is None:
                raise SealedSetError(
                    f"refusing to seal {self.root}: {rel} was written in "
                    "plaintext outside the sealed writer"
                )
            self._codecs[rel] = codec
            self._hashes[rel] = _sha256(raw)

    def finalize(self, *, adopt_external: bool = False) -> str:
        """Check the directory holds exactly what was written, seal the index,
        and return the set digest. Refuses any unexpected file.

        ``adopt_external`` (run directories) also accepts files another
        component wrote directly, but only two kinds: a structural file the
        inventory names (lock and claim files), and ciphertext from another
        keyed store (durable checkpoints, :func:`crypto.is_encrypted`). Any
        other file is plaintext that escaped the writer and is refused.
        """
        with self._mutation():
            return self._finalize_locked(adopt_external=adopt_external)

    def _finalize_locked(
        self,
        *,
        adopt_external: bool = False,
        transient: frozenset[str] = frozenset(),
        root_identity: Optional[tuple[int, int]] = None,
        payload: Optional[_Payload] = None,
    ) -> str:
        """:meth:`finalize` inside the mutation lock. ``transient`` names the
        files this writer itself keeps for a rollback (:meth:`commit`), never
        part of the set; the index is written only into the directory whose
        device and inode are ``root_identity`` (:func:`_pinned_root`), once
        every file is hashed and the set and a pinned ``payload``'s
        directory are checked again (:meth:`_write_header`): never an index
        naming a file no longer at its path."""
        if adopt_external:
            self._adopt_external()
        expected = {_physical(rel, c): rel for rel, c in self._codecs.items()}
        present = [name for name in _disk_files(self.root) if name not in transient]
        unexpected = sorted(set(present) - set(expected))
        if unexpected:
            raise SealedSetError(
                f"refusing to seal {self.root}: file(s) were written "
                "outside the sealed writer: " + ", ".join(unexpected)
            )
        missing = sorted(set(expected) - set(present))
        if missing:
            raise SealedSetError(
                f"refusing to seal {self.root}: missing " + ", ".join(missing)
            )
        files: dict[str, dict[str, str]] = {}
        for physical, rel in sorted(expected.items()):
            actual = _sha256(_read_entry(self.root / physical))
            if actual != self._hashes[rel]:
                raise SealedSetError(
                    f"refusing to seal {self.root}: {rel} changed outside "
                    "the sealed writer"
                )
            files[rel] = {"codec": self._codecs[rel], "sha256": actual}
        # Entries the reopened index listed whose owner removed them stay
        # listed (open drops them again): never erased by a later write.
        indexed = {**self._gone, **files}
        index = json.dumps({"kind": self.kind, "files": indexed}, sort_keys=True)
        self._header["index"] = base64.b64encode(
            self._key.seal(index.encode("utf-8"), aad=_index_aad(self.kind))
        ).decode("ascii")
        digest = _sha256(_canonical(files))
        # Informational copy for inventories; the authenticated value is
        # the one recomputed from the sealed index on open.
        self._header["set_digest"] = digest
        if self._new and isinstance(self._key, V3Key) and self.kind != "bundle":
            self._close_bucket()
        self._write_header(root_identity, payload)
        # A later finalize on this writer keeps what this one published.
        self._indexed = frozenset(indexed)
        return digest

    def _close_bucket(self) -> None:
        """The set is written: its bucket record loses the runtime stanza, so
        from now on only the viewer, organization or recovery key opens it.
        A bundle keeps it: programs replay unattended."""
        from openadapt_flow import key_hierarchy as kh

        bucket = getattr(self._key, "bucket", None)
        if bucket is None:
            return
        try:
            kh.close(bucket)
        except kh.KeyHierarchyError as exc:
            raise SealedSetError(f"refusing to seal {self.root}: {exc}") from exc
        if "bucket_record" in self._header:
            self._header["bucket_record"] = bucket.record
        self._new = False


# -- path-based helpers ------------------------------------------------------
#
# Command code keeps passing ordinary ``Path`` objects. These helpers find the
# sealed set (or the active writer) that contains a path and route the read or
# write through it.

_WRITERS: dict[str, SealedSetWriter] = {}
_STATE_LOCK = threading.RLock()


def _abs(path: Path | str) -> str:
    """``path`` with its directory resolved through the file system, never
    lexically first: ``link/..`` is the link target's parent, the directory
    every open reaches. A last component that is a name stays as it is, so
    a link there is still the set's entry, never its target."""
    head, tail = os.path.split(os.fspath(path))
    if tail in ("", os.curdir, os.pardir):
        return os.path.realpath(os.fspath(path))
    return os.path.join(os.path.realpath(head), tail)


@contextmanager
def writing(
    root: Path | str,
    kind: Kind,
    passphrase: str,
    *,
    resume: bool = False,
) -> Iterator[SealedSetWriter]:
    """Route every helper write under ``root`` through one sealed writer and
    finalize it when the block succeeds. On error the set stays unfinalized,
    which every reader refuses."""
    writer = SealedSetWriter(root, kind, passphrase, resume=resume)
    register_writer(writer)
    try:
        yield writer
        writer.finalize()
    finally:
        unregister_writer(writer)


def _root_key(root: Path | str) -> str:
    """The key a writer is registered under: its root's physical path, so
    every name for the directory (a symlink to it, ``link/..``) finds it."""
    return os.path.realpath(os.fspath(root))


def register_writer(writer: SealedSetWriter) -> None:
    """Register ``writer`` under its root's physical path, resolved once
    here: the key it is unregistered by, wherever a link to it points by
    then."""
    with _STATE_LOCK:
        writer.registry_key = _root_key(writer.root)
        _WRITERS[writer.registry_key] = writer


def unregister_writer(writer: SealedSetWriter) -> None:
    with _STATE_LOCK:
        key = writer.registry_key or _root_key(writer.root)
        if _WRITERS.get(key) is writer:
            _WRITERS.pop(key, None)


def active_writer(root: Path | str) -> Optional[SealedSetWriter]:
    with _STATE_LOCK:
        return _WRITERS.get(_root_key(root))


def _set_root(directory: str, writers: tuple[str, ...]) -> Optional[str]:
    """``directory`` (a physical path) as a registered writer's key or a
    sealed set's root; None when it is neither. A writer reached by another
    spelling of its root (another case on a case-insensitive disk) is found
    by device and inode."""
    if directory in writers:
        return directory
    if not os.path.isfile(os.path.join(directory, HEADER)):
        return None
    try:
        found = os.stat(directory)
    except OSError:
        return directory
    for key in writers:
        try:
            if os.path.samestat(found, os.stat(key)):
                return key
        except OSError:
            continue
    return directory


#: Symbolic links followed above a set before a path refuses (a loop).
_MAX_LINKS = 40


#: Windows: a reparse point that stands for another name (a symbolic link, a
#: directory junction, a mount point), as ``os.lstat``'s ``st_reparse_tag``.
_NAME_SURROGATE = 0x20000000


def _is_link(step: str, found: os.stat_result) -> bool:
    """Whether the entry ``step`` (``found`` by ``os.lstat``) stands for
    another name: a symbolic link, or on Windows a directory junction or any
    name-surrogate reparse point, which ``S_ISLNK`` does not report."""
    if stat.S_ISLNK(found.st_mode):
        return True
    if getattr(found, "st_reparse_tag", 0) & _NAME_SURROGATE:
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction is not None and isjunction(step))


def _link_target(step: str) -> Optional[list[str]]:
    """The names a link at ``step`` (:func:`_is_link`) stands for, followed
    one hop at a time so every directory its target passes through is
    checked for a set like any other: a relative target's own names, an
    absolute one's from its physical anchor. None when ``step`` is no link
    (or not there yet)."""
    try:
        if not _is_link(step, os.lstat(step)):
            return None
    except OSError:
        return None  # not there (yet): nothing to resolve
    target = os.readlink(step)
    if not os.path.isabs(target):
        return list(PurePath(target).parts)
    anchor, *names = PurePath(target).parts
    return [os.path.realpath(anchor), *names]


def _locate(path: Path | str) -> tuple[Optional[str], str]:
    """Return ``(root, rel)`` of the writer or sealed set holding ``path``.

    The path is walked one component at a time. Above a set's root every
    component is resolved through the file system (a symlink to the run or
    into it, ``link/..``), a link one hop at a time, so any name for a run or
    a directory in it reaches its physical root and the writer registered
    there. Below the root nothing is collapsed: a symlink
    or a ``..`` there would lead out of (or around) the set, so it refuses
    (:class:`SealedSetError`) rather than read or write anything, plaintext
    above all. The nearest set owns the path: a writer on an ancestor
    directory never shadows a sealed set nested closer to it. The last
    component stays a name, so a link there is the set's entry, never its
    target."""
    raw = os.fspath(path)
    given = PurePath(raw)
    if given.drive and not given.root:
        # Drive-relative (``D:report.json``, Windows): from that drive's own
        # current directory, walked from its anchor like any other path, so
        # a set above that directory is found.
        raw = os.path.join(os.path.realpath(given.drive), *given.parts[1:])
    elif not os.path.isabs(raw):
        raw = os.path.join(os.getcwd(), raw)
    parts = list(PurePath(raw).parts)
    anchor, names = parts[0], parts[1:]
    leaf = names.pop() if names and names[-1] != os.pardir else None
    current = os.path.realpath(anchor)
    inside: list[str] = []
    with _STATE_LOCK:
        writers = tuple(_WRITERS)  # the walk itself holds no lock
    # The anchor (``/``, a drive, a UNC share) may be a set's root itself.
    found = _set_root(current, writers)
    pending = names[::-1]  # a stack: a link's names are pushed in its place
    hops = 0
    while pending:
        name = pending.pop()
        if found is None:
            if name == os.pardir:
                current = os.path.dirname(current)
                continue
            if os.path.isabs(name):  # an absolute link target's anchor
                # A new anchor (``/``, a drive such as ``D:\\``, a UNC share)
                # may be a set's root itself, as the path's own anchor may.
                current = name
                found = _set_root(current, writers)
                continue
            step = os.path.join(current, name)
            ahead = _link_target(step)
            if ahead is not None:
                hops += 1
                if hops > _MAX_LINKS:
                    raise SealedSetError(f"refusing {path}: too many symbolic links")
                pending.extend(reversed(ahead))
                continue
            current = step
            found = _set_root(current, writers)
            continue
        if name == os.pardir:
            raise SealedSetError(
                f"refusing {path}: '..' below sealed set {found} leaves it"
            )
        step = os.path.join(current, name)
        try:
            entry: Optional[os.stat_result] = os.lstat(step)
        except (FileNotFoundError, NotADirectoryError):
            entry = None  # not made yet: the writer makes it in the set
        mode = entry.st_mode if entry is not None else None
        if entry is not None and _is_link(step, entry):
            raise SealedSetError(
                f"refusing {path}: {step} is a symbolic link inside sealed "
                f"set {found}; nothing is read or written through it"
            )
        current = step
        inside.append(name)
        nested = _set_root(current, writers) if mode is not None else None
        if nested is not None:
            found, inside = nested, []
    if found is None:
        full = current if leaf is None else os.path.join(current, leaf)
        return None, full
    rel = "/".join(inside + ([leaf] if leaf is not None else []))
    return found, rel


def open_set(root: Path | str, key: Optional[str] = None) -> SealedSet:
    """Open and verify a fresh caller-owned reader for this request.

    Reuse the returned handle explicitly within an operation, rather than
    retaining credentials or readers across unrelated calls.
    """
    base = _abs(root)
    header = read_header(base)
    passphrase = _require_passphrase(Path(base), str(header["kind"]), key)
    try:
        return SealedSet.open(base, passphrase)
    except crypto.CryptoError as exc:
        if key is None and not _configured(str(header["kind"])):
            # Opened with the local key because nothing was configured: the
            # set was most likely sealed with a deployment key that isn't set.
            raise SealedSetKeyError(
                missing_key_message(Path(base), str(header["kind"]))
                + " (The local key did not open it.)"
            ) from exc
        raise


def store_passphrase_of(writer: "SealedSetWriter") -> Optional[str]:
    """:func:`store_passphrase` of an open writer's set."""
    key = getattr(writer, "_key", None)
    return key.store_passphrase if isinstance(key, V3Key) else None


def store_passphrase(run_dir: Path | str) -> Optional[str]:
    """The passphrase for another store's containers inside a version 3 run
    (durable checkpoints, approvals, transition evidence), or None when
    ``run_dir`` is not one.

    It is derived from the set's data key, so it is the same for every
    process and every leg of a run, and a shred of the set's bucket makes
    those containers unreadable everywhere, backups included. Only the
    header is opened (and authenticated), so a run that has not been
    finalized yet, such as one paused mid-leg, still resolves it. A shredded
    set, or one no key here opens, refuses: nothing falls back to the
    long-lived local passphrase.
    """
    base = _abs(run_dir)
    writer = active_writer(base)
    if writer is not None:
        return store_passphrase_of(writer)
    if not is_sealed(base):
        return None
    header = read_header(base)
    if header.get("version") != ENVELOPE_VERSION:
        return None
    return _open_v3(header).store_passphrase


def _configured(kind: str) -> bool:
    return bool(os.environ.get(crypto.ENV_KEY) or os.environ.get(RECORDING_ENV_KEY))


def _reader(root: str) -> SealedSet | SealedSetWriter:
    with _STATE_LOCK:
        writer = _WRITERS.get(root)
    if writer is not None:
        return writer
    return open_set(root)


def sealed_root(path: Path | str) -> Optional[Path]:
    """The sealed set or active writer root that contains ``path``."""
    root, _rel = _locate(path)
    return Path(root) if root is not None else None


def is_sealed_path(path: Path | str) -> bool:
    """Whether ``path`` is, or is inside, a sealed set or active writer."""
    full = _abs(path)
    with _STATE_LOCK:
        if _root_key(path) in _WRITERS:
            return True
    return is_sealed(full) or sealed_root(path) is not None


def resolve(
    path: Path | str,
) -> tuple[Optional[Path], str, Optional[SealedSetWriter]]:
    """``path``'s sealed root, its path within it, and the writer registered
    on that root, all from one registry lookup, so a caller checks and reads
    through the one handle (None when no writer is active)."""
    with _STATE_LOCK:
        root, rel = _locate(path)
        writer = _WRITERS.get(root) if root is not None else None
    return (Path(root) if root is not None else None), rel, writer


def read_bytes(path: Path | str) -> bytes:
    root, rel = _locate(path)
    if root is None:
        from openadapt_flow.private_file import read_regular_file

        # A regular file only, opened without following a link or blocking:
        # a FIFO there would stall the reader, perhaps under a run's lock.
        return read_regular_file(Path(path))
    return _reader(root).read_bytes(rel)


def read_text(path: Path | str, encoding: str = "utf-8") -> str:
    return read_bytes(path).decode(encoding)


def is_file(path: Path | str) -> bool:
    root, rel = _locate(path)
    if root is None:
        return Path(path).is_file()
    return _reader(root).is_file(rel)


def exists(path: Path | str) -> bool:
    root, rel = _locate(path)
    if root is None:
        return os.path.exists(_abs(path))
    reader = _reader(root)
    return reader.is_file(rel) or reader.is_dir(rel)


def is_dir(path: Path | str) -> bool:
    full = _abs(path)
    with _STATE_LOCK:
        if _root_key(path) in _WRITERS:
            return True
    if is_sealed(full):
        return True
    root, rel = _locate(path)
    if root is None:
        return os.path.isdir(full)
    return _reader(root).is_dir(rel)


def list_files(directory: Path | str, pattern: str = "*") -> list[Path]:
    """Files directly or recursively under ``directory`` matching ``pattern``
    (``fnmatch`` on the path relative to ``directory``)."""
    full = _abs(directory)
    with _STATE_LOCK:
        writer = _WRITERS.get(_root_key(directory))
    if writer is not None:
        root, prefix = _root_key(directory), ""
    elif is_sealed(full):
        root, prefix = full, ""
    else:
        root_opt, rel = _locate(directory)
        if root_opt is None:
            base = Path(full)
            if not base.is_dir():
                return []
            return sorted(
                p
                for p in base.rglob("*")
                if p.is_file()
                and fnmatch.fnmatchcase(p.relative_to(base).as_posix(), pattern)
            )
        root, prefix = root_opt, rel.rstrip("/") + "/"
    reader = _reader(root)
    out = []
    for name in reader.files(prefix):
        tail = name[len(prefix) :]
        if fnmatch.fnmatchcase(tail, pattern):
            out.append(Path(root) / name)
    return out


def open_text(path: Path | str, encoding: str = "utf-8") -> io.StringIO:
    """A readable text stream over ``path`` (decrypted in memory if sealed)."""
    return io.StringIO(read_text(path, encoding))


def write_bytes(
    path: Path | str,
    data: bytes,
    *,
    key: Optional[str] = None,
    sealed_only: bool = False,
    before_replace: Optional[Callable[[], None]] = None,
    overwrite: bool = True,
    expected: Optional[bytes] = None,
    root_identity: Optional[tuple[int, int]] = None,
    parent_identity: Optional[tuple[int, int]] = None,
) -> bool:
    """Write ``path``; sealed if it lies in an active writer or a sealed set.

    ``sealed_only`` refuses (``PermissionError``) instead of writing plaintext
    when ``path`` turns out not to be sealed, in the same lookup as the write.
    ``before_replace`` runs inside the set's mutation lock, right before the
    file and the index are committed; when it raises, nothing is written.
    A finished set's file and index are replaced whole or not at all
    (:meth:`SealedSetWriter.commit`). With ``overwrite=False`` an existing
    file is kept (False): in a sealed set checked inside the writer's own
    mutation-lock hold, never by a look before it. In a sealed set,
    ``expected`` replaces only a file holding exactly those bytes (False
    otherwise), and ``root_identity`` (the device and inode of the set's
    directory the caller holds) refuses a set whose directory is another
    by then (:class:`SealedSetReplaced`), before the writer opens it and
    inside its hold; the bytes then go through handles on it, and on
    ``path``'s directory, checked against ``parent_identity`` when given (a
    run inside the set), never by a path.
    """
    root, rel = _locate(path)
    if root is None:
        if expected is not None or root_identity is not None or parent_identity:
            raise PermissionError(f"{path} is not in a sealed set; not written")
        if sealed_only:
            raise PermissionError(f"{path} is not in a sealed set; not written")
        if before_replace is not None:
            before_replace()
        target = Path(path)
        if not overwrite:
            try:
                with open(target, "xb") as fh:
                    fh.write(data)
            except FileExistsError:
                return False
            return True
        target.write_bytes(data)
        return True
    with _STATE_LOCK:
        writer = _WRITERS.get(root)
    if writer is not None:
        return writer.write(
            rel,
            data,
            before_write=before_replace,
            overwrite=overwrite,
            expected=expected,
            root_identity=root_identity,
            parent_identity=parent_identity,
        )
    _require_root(Path(root), root_identity)
    kind = header_kind(root)
    passphrase = _require_passphrase(Path(root), kind, key)
    resumed = SealedSetWriter(
        root, kind, passphrase, resume=True, root_identity=root_identity
    )
    committed = resumed.commit(
        rel,
        data,
        before_commit=before_replace,
        overwrite=overwrite,
        expected=expected,
        root_identity=root_identity,
        parent_identity=parent_identity,
    )
    return committed is not None


@contextmanager
def side_lock(path: Path | str, purpose: str) -> Iterator[None]:
    """A lock for one operation on ``path`` that also writes through the
    sealed set (whose writer takes the set's own lock for each write, and
    can't be nested inside it): one per physical directory and purpose, so
    every name for one directory (``/var`` and ``/private/var``, a symlink,
    ``link/..``) takes the same lock. It is a file beside the physical run
    directory (:func:`~.sealed_maintenance.run_lock_path`), derived from the
    directory alone: two processes with different
    ``OPENADAPT_SEALED_LOCK_DIR``, at-rest homes, ``TMPDIR`` or ``HOME``
    take the same one. The set's own lock directory is taken too, so one it
    can't use refuses here, before anything is read."""
    from openadapt_flow.sealed_maintenance import file_lock, named_lock, run_lock_path

    name = f"side:{purpose}:".encode("ascii") + _physical_identity(path)
    # The run lock's path first: a set it refuses (a volume root) refuses
    # before any lock file is made.
    lock_path = run_lock_path(path, purpose)
    with named_lock(name), file_lock(lock_path):
        yield


def _physical_identity(path: Path | str) -> bytes:
    """What names ``path``'s directory whatever path reaches it: its device
    and inode while it exists, else its resolved, case-folded path."""
    resolved = os.path.normcase(os.path.realpath(os.fspath(path)))
    try:
        found = os.stat(resolved)
    except FileNotFoundError:
        return os.fsencode(resolved)
    return f"{found.st_dev}:{found.st_ino}".encode("ascii")


def replace_bytes(path: Path | str, data: bytes) -> None:
    """Replace ``path`` atomically: through its sealed set when it lies in
    one (whose writer replaces files atomically), else by a rename."""
    if is_sealed_path(path):
        write_bytes(path, data)
        return
    target = Path(path)
    tmp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)


def write_text(
    path: Path | str, text: str, *, encoding: str = "utf-8", key: Optional[str] = None
) -> None:
    write_bytes(path, text.encode(encoding), key=key)


def append_line(path: Path | str, line: str) -> None:
    """Append one line to ``path`` (a sealed line log inside a writer)."""
    root, rel = _locate(path)
    if root is not None:
        with _STATE_LOCK:
            writer = _WRITERS.get(root)
        if writer is None:
            raise SealedSetError(
                f"cannot append to {rel} in finalized sealed set {root}"
            )
        writer.append_line(rel, line)
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line.rstrip("\n") + "\n")


def unlink(
    path: Path | str, *, missing_ok: bool = False, key: Optional[str] = None
) -> None:
    root, rel = _locate(path)
    if root is None:
        Path(path).unlink(missing_ok=missing_ok)
        return
    with _STATE_LOCK:
        writer = _WRITERS.get(root)
    if writer is not None:
        writer.unlink(rel, missing_ok=missing_ok)
        return
    kind = header_kind(root)
    resumed = SealedSetWriter(
        root, kind, _require_passphrase(Path(root), kind, key), resume=True
    )
    resumed.unlink(rel, missing_ok=missing_ok)
    resumed.finalize()


def require_readable(path: Path | str, what: str) -> None:
    """Refuse a sealed directory in a command that cannot read one."""
    if is_sealed_path(path):
        root = sealed_root(path) or Path(path)
        kind = header_kind(root) if is_sealed(root) else "bundle"
        raise SealedSetError(
            f"{what} does not read encrypted {kind}s, and Flow will not decrypt "
            f"{root} to disk for it. Use an unencrypted copy inside your managed "
            "storage, or a command that reads sealed input."
        )


# -- recipients and shredding --------------------------------------------------


def _replace_header(root: Path, header: dict[str, object]) -> None:
    raw = json.dumps(header, indent=2, sort_keys=True).encode("utf-8")
    path = root / HEADER
    tmp = path.with_name(f".{HEADER}.{secrets.token_hex(6)}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)
    if os.name == "posix":
        fd = open_binary(root, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def restore(root: Path | str) -> str:
    """Restore a set that only the recovery code opens (a backup on a new or
    reset computer): open it with ``OPENADAPT_RECOVERY_CODE``, wrap its
    bucket to this computer's device key, and re-stamp the header MACs. From
    then on it opens here like a set written here. The person runs this on
    purpose (``at-rest restore DIR --yes``); a set from a header is never
    opened by the recovery code silently. Returns the device fingerprint."""
    from openadapt_flow import key_hierarchy as kh

    base = Path(_abs(root))
    with mutation_lock(base):
        header = read_header(base)
        if header.get("version") != ENVELOPE_VERSION or not isinstance(
            header.get("bucket_record"), dict
        ):
            raise SealedSetError(
                f"{base} keeps no key record in its header; only a solo-mode "
                "encrypted set is restored with the recovery code"
            )
        key = _open_v3(header, restore=True)
        bucket = key.bucket
        try:
            stanza = kh.device_stanza(bucket)  # type: ignore[arg-type]
        except kh.KeyHierarchyError as exc:
            raise SealedSetError(f"Not restoring {base}: {exc}") from exc
        raw_record = header["bucket_record"]
        assert isinstance(raw_record, dict)
        record = dict(raw_record)
        stanzas = [
            s for s in record.get("stanzas", []) if s.get("fpr") != stanza["fpr"]
        ]
        record["stanzas"] = [*stanzas, stanza]
        header["bucket_record"] = record
        key.stamp(header)
        _replace_header(base, header)
        return stanza["fpr"]


def key_record_of(root: Path | str) -> Optional[dict[str, object]]:
    """The bucket record of a version 3 set (no key material in the clear):
    inline in the header, or this computer's local copy. None otherwise."""
    from openadapt_flow import key_hierarchy as kh

    header = read_header(root)
    if header.get("version") != ENVELOPE_VERSION or header.get("shredded"):
        return None
    inline = header.get("bucket_record")
    try:
        return kh.find_record(
            header.get("key_ref") or {},  # type: ignore[arg-type]
            inline if isinstance(inline, dict) else None,
        )
    except kh.KeyHierarchyError:
        return None


_SHRED_HEADER_FIELDS: Final[tuple[str, ...]] = (
    "bucket_record",
    "stanzas",
    "wrapped_key",
    "salt",
    "kdf",
    "kdf_n",
    "kdf_r",
    "kdf_p",
    "mac",
    "bucket_mac",
)


def _delete_store_files(base: Path) -> list[str]:
    """Delete the other stores' ciphertext inside a shredded set (durable
    checkpoints, approvals). Idempotent; the set's own files stay, as
    ciphertext nobody can open."""
    removed: list[str] = []
    for rel in _disk_files(base):
        path = base / rel
        try:
            data = _read_entry(path)
        except OSError:
            continue
        if data[: len(crypto.SET_FILE_MAGIC)] in (
            crypto.SET_FILE_MAGIC,
            crypto.SET3_FILE_MAGIC,
        ):
            continue  # the set's own ciphertext, now unopenable
        if crypto.is_encrypted(data):
            path.unlink()
            removed.append(rel)
    return removed


def _finish_shred(base: Path, header: dict[str, object]) -> dict[str, object]:
    """Carry an interrupted or incomplete shred forward: delete any store
    ciphertext still there, and retry the archive deletion this computer
    recorded as pending. The header of a shredded set has no MAC, so nothing
    here is chosen by it: the archive retry acts only on this computer's own
    pending marker."""
    from openadapt_flow import key_hierarchy as kh

    previous = header.get("shred_record")
    record: dict[str, object] = dict(previous) if isinstance(previous, dict) else {}
    deleted = [*record.get("store_files_deleted", []), *_delete_store_files(base)]  # type: ignore[misc]
    record["store_files_deleted"] = deleted
    record["stores_deleted"] = True
    bucket_id = record.get("bucket_id")
    archive_done = record.get("archive_complete", record.get("complete")) is not False
    if not archive_done and isinstance(bucket_id, str):
        try:
            archive_done = kh.retry_shred(bucket_id)
        except kh.KeyHierarchyError:
            archive_done = False
        if archive_done:
            record["copies_destroyed"] = [
                *record.get("copies_destroyed", []),  # type: ignore[misc]
                "archive",
            ]
    record["archive_complete"] = archive_done
    record["complete"] = archive_done
    header["shred_record"] = record
    _replace_header(base, header)
    if archive_done and isinstance(bucket_id, str):
        try:
            kh.clear_pending_shred(bucket_id)
        except kh.KeyHierarchyError:
            pass
    return record


def shred(root: Path | str) -> dict[str, object]:
    """Crypto-shred a sealed set.

    A version 3 set: authenticate its header with a key this computer holds
    (so a changed header can't point the deletion at another set's key),
    then destroy its bucket key's tracked copies (this computer's record,
    overwritten then deleted, and the copy in the archive the set was
    written to), drop the record and data-key stanza from the header, and
    delete the durable checkpoints and other stores' ciphertext inside it.
    The shred record says ``complete`` only after the last of these. In solo
    mode (record inline) this reaches only the copy on this disk: backups
    still hold a record the recovery key opens. An older set loses its salt
    (v1) or wrapped key (v2) instead. Returns the shred record. It can't be
    undone.
    """
    from openadapt_flow import key_hierarchy as kh

    base = Path(_abs(root))
    with mutation_lock(base):
        header = read_header(base)
        if header.get("shredded"):
            return _finish_shred(base, header)
        shred_record: dict[str, object] = {
            "schema": kh.SHRED_SCHEMA,
            "copies_destroyed": [],
            "complete": True,
        }
        if header.get("version") == ENVELOPE_VERSION:
            try:
                key = _open_v3(header)
            except SealedSetKeyError as exc:
                raise SealedSetKeyError(
                    f"Not shredding {base}: no key this computer holds "
                    f"authenticates its header ({exc}), so Flow can't tell which "
                    "key it may destroy. Nothing was destroyed. Shred it where "
                    "it was written, or as the organization (its archive record "
                    f"in {kh.buckets_dir()} and {kh.ORG_KEY_FILE_ENV})."
                ) from exc
            bucket = key.bucket
            records = header.get("records") or bucket.record.get("records")  # type: ignore[attr-defined]
            location = header.get("key_archive")
            try:
                shred_record = kh.shred(
                    bucket.bucket_id,  # type: ignore[attr-defined]
                    records=str(records) if records else None,
                    key_archive=str(location) if location else None,
                )
            except kh.KeyHierarchyError as exc:
                raise SealedSetError(f"Not shredding {base}: {exc}") from exc
        for name in _SHRED_HEADER_FIELDS:
            header.pop(name, None)
        header["shredded"] = True
        header["version"] = ENVELOPE_VERSION
        header.setdefault("set_id", secrets.token_hex(16))
        # Durable progress: not complete until the store files are gone too.
        shred_record["archive_complete"] = shred_record.get("complete") is not False
        shred_record["complete"] = False
        shred_record["stores_deleted"] = False
        shred_record["store_files_deleted"] = []
        header["shred_record"] = shred_record
        _replace_header(base, header)
        return _finish_shred(base, header)


__all__ = [
    "BUNDLE_FILES",
    "ENVELOPE_VERSION",
    "V3Key",
    "key_record_of",
    "shred",
    "store_passphrase",
    "HEADER",
    "LIBRARY_FILES",
    "RECORDING_ENV_KEY",
    "RECORDING_FILES",
    "SANITIZED_FILES",
    "SealedSet",
    "SealedSetError",
    "SealedSetKeyError",
    "SealedSetRestoreRequired",
    "restore",
    "SealedSetWriter",
    "append_line",
    "classify",
    "exists",
    "inventory",
    "is_dir",
    "is_file",
    "is_sealed",
    "is_sealed_path",
    "list_files",
    "missing_key_message",
    "open_set",
    "open_text",
    "passphrase_for",
    "read_bytes",
    "read_text",
    "recording_key",
    "require_readable",
    "sealed_root",
    "unlink",
    "write_bytes",
    "write_text",
    "writing",
]
