"""Local Ed25519 key for self-signed Execute receipts.

The key lives under the operator's data directory. Nothing here talks to
OpenAdapt Cloud or to ``openadapt.ai``.

File primitives live in ``_key_files``, the publish lock in ``_key_lock``, and
signing and role records in ``_key_roles``; every name is re-exported here.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import os
import stat
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from types import TracebackType

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from openadapt_flow.execute import _key_files, _key_lock, _key_roles
from openadapt_flow.execute._key_files import (
    _DIR_FDS,
    _KEY_NAME,
    _LINK_AT,
    _LOCK_NAME,
    _NO_EXCLUSIVE_RENAME,
    _PUB_NAME,
    _READ_FLAGS,
    _READ_ONLY,
    _ROLE_LOCK_NAME,
    _ROLE_NAME,
    _SEARCH_FLAG,
    _T,
    _THREAD_LOCKS,
    _THREAD_LOCKS_GUARD,
    DEMO_KEY_DIR,
    HardLinkedKey,
    NotRegularFile,
    _atomic_write,
    _atomic_write_at,
    _close_all,
    _dir_identity,
    _entry_is,
    _fd_path,
    _first_use_lock,
    _held_path,
    _hold_dir,
    _hold_parent,
    _lexists_at,
    _open_below,
    _open_dir,
    _open_lock_file,
    _read_regular,
    _read_regular_bytes,
    _rename_noreplace,
    _rename_noreplace_at,
    _search_only,
    _unpublish,
    _write_new,
    _write_new_at,
)
from openadapt_flow.execute._key_lock import (
    _LEGACY_PID,
    _LOCK_AT,
    _OWNER_PREFIX,
    _PIN_DENIES_DELETE,
    _PIN_WAIT_S,
    _PLACEHOLDER_SENTINEL,
    _PLACEHOLDERS,
    _STAGING_SUFFIX,
    _STALE_PUBLISH_LOCK_S,
    _UNREADABLE_LOCK_WAIT_S,
    LockDirReadOnly,
    _acquire_owned_dir,
    _break_held_legacy_lock,
    _break_held_stale_lock,
    _break_legacy_lock,
    _break_stale_lock,
    _clear_dead_staging,
    _clear_dead_staging_beside,
    _clear_dead_stagings,
    _delete_by_handle,
    _DirPin,
    _discard_staging,
    _held_where_read_only,
    _install_lock,
    _Lock,
    _open_pinned_dir,
    _owned_dir_lock,
    _pid_alive,
    _publish_dir_lock,
    _publish_exclusive,
    _publish_exclusive_at,
    _release_owned_dir,
)
from openadapt_flow.execute._key_roles import (
    _P,
    ISSUERS_DIR,
    ROLE_BINDING_SCHEMA,
    _archived_role,
    _check_role_record,
    _check_role_records,
    _issuer_path,
    _key_record_name,
    _list_records,
    _logical_path,
    _names_another_key,
    _no_duplicate_keys,
    _public_raw,
    _publish_role_record,
    _read_issuer,
    _read_issuer_at,
    _read_record,
    _read_record_bytes,
    _read_role_record,
    _refuse_other_role,
    _reject_json_constant,
    _role_binding,
    _role_bytes,
    _role_names,
    _same_file,
    _spellings,
    _walk_start,
    archived_issuer,
    check_role_slot,
    fingerprint_of,
    remember_issuer,
    role_record_name,
    sign_bytes,
    sign_role_binding,
    verify_role_binding,
    verify_signature,
)


def key_dir(data_dir: Path) -> Path:
    return data_dir / "keys"


def load_or_create_private_key(
    data_dir: Path,
    *,
    demo: bool | None = None,
    extra_key_dirs: tuple[Path, ...] = (),
) -> Ed25519PrivateKey:
    """Return the local signing key, generating it on first start.

    First use is serialized per key directory, across threads and processes:
    every caller racing on an empty directory gets the one key on disk. With
    ``demo``, the key is bound to that role (:func:`bind_key_role`, checking
    ``extra_key_dirs`` too) before it is returned, so it never signs
    anything under the other role. The role is bound while the directory
    the key was read from is still held open, so the key file is resolved
    once.
    """
    bind = None
    if demo is not None:
        bind = functools.partial(
            bind_key_role, data_dir, demo=demo, extra_key_dirs=extra_key_dirs
        )
    return _load_or_create(
        _logical_path(Path(data_dir)).resolve(), demo=demo, bind=bind
    )


#: Binds a key's role, given the key and the directory it was read from.
_Bind = Callable[..., None]


def _load_or_create(
    data_dir: Path, *, demo: bool | None = None, bind: _Bind | None = None
) -> Ed25519PrivateKey:

    directory = key_dir(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / _KEY_NAME
    if os.path.lexists(path):  # a FIFO or a dangling link is refused, not replaced
        try:
            return _load(path, demo=demo, bind=bind, pub=True)
        except ValueError as exc:
            # A key still linked twice may be a publisher's temporary link,
            # removed before it lets go of the lock, or one a publisher that
            # died left behind: read it again then.
            if not isinstance(exc.__cause__, HardLinkedKey):
                raise
            _clear_dead_staging_beside(path, directory)
    with contextlib.ExitStack() as stack:
        held = _key_files._hold_dir(stack, directory)
        stack.enter_context(_key_files._first_use_lock(directory, dir_fd=held))
        if os.path.lexists(path):  # another caller generated it meanwhile
            _clear_dead_staging(directory, path.name, dir_fd=held)
            return _load(path, demo=demo, bind=bind, pub=True)
        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        # The private key first, published by exclusive create, so one key
        # wins even where no cross-process lock exists; a loser adopts the
        # winner's key. Only then the public half, always derived from the
        # key read back from disk, so a caller stopped mid-race never leaves
        # its own. A role is bound to that key too.
        _key_lock._publish_exclusive(path, pem, mode=0o600)
        return _load(path, demo=demo, bind=bind, pub=True)


def _with_public_half(
    directory: Path, key: Ed25519PrivateKey, *, dir_fd: int | None = None
) -> Ed25519PrivateKey:
    """Write ``ed25519.pub`` from ``key`` when it is missing or another key's;
    with ``dir_fd``, by name in that open directory, beside the key's own
    role record however ``directory`` is renamed meanwhile."""
    pub = directory / _PUB_NAME
    line = _pub_line(key)
    try:
        if dir_fd is None:
            current: bytes | None = _key_files._read_regular_bytes(pub)
        else:
            current = _key_files._read_regular_bytes(_PUB_NAME, dir_fd=dir_fd)
    except OSError:
        current = None
    if current == line:
        return key
    if dir_fd is None:
        _atomic_write(pub, line, mode=0o644)
    else:
        _atomic_write_at(_PUB_NAME, line, mode=0o644, dir_fd=dir_fd)
    return key


def _pub_line(key: Ed25519PrivateKey) -> bytes:
    raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return raw.hex().encode("ascii") + b"\n"


def _load(
    path: Path,
    *,
    demo: bool | None = None,
    bind: _Bind | None = None,
    pub: bool = False,
) -> Ed25519PrivateKey:
    """The key at ``path``, read from its resolved directory held open, so
    with ``demo`` its role record and the issuer archives in that directory,
    its parent and its grandparent are checked in the same directories the
    key came from, and with ``bind`` its role is bound there (given the key,
    the :class:`PinnedKeyDir` and the slot ``path`` is in, held open from
    before the key is read), before the directories are let go. The key
    file is found through that held slot: a key file in it is read from it,
    and a symlink there is read as the slot links it now, so a slot swapped
    meanwhile never pairs one slot's key with another's records. With
    ``pub``, the public half is written into that slot too."""
    path = Path(path)
    with contextlib.ExitStack() as stack:
        slot_fd = None
        if bind is not None or pub:
            slot_fd = _key_files._hold_dir(stack, path.parent)
        try:
            real, held, expect = _key_in_slot(path, slot_fd)
            pinned = stack.enter_context(
                PinnedKeyDir(real.parent, dir_fd=slot_fd if held else None)
            )
            data, _ = pinned.read_key(real.name, expect=expect)
            loaded = serialization.load_pem_private_key(data, password=None)
            if not isinstance(loaded, Ed25519PrivateKey):
                raise ValueError(f"execute-ref key is not Ed25519: {path}")
            if demo is not None:
                pinned.check_role(loaded, demo=demo)
        except OSError as exc:
            raise ValueError(f"execute-ref key {path} cannot be read ({exc})") from exc
        if bind is not None:
            bind(loaded, pinned=pinned, slot_fd=slot_fd)
        if pub:
            _with_public_half(path.parent, loaded, dir_fd=slot_fd)
    return loaded


def _key_in_slot(
    path: Path, slot_fd: int | None
) -> tuple[Path, bool, tuple[int, int] | None]:
    """Where the key file ``path`` is, seen through its slot ``slot_fd``
    held open: the file's resolved path; whether it is in that slot itself;
    and, for a symlink there, the device and inode of the file it links to
    now, which the file read must be. Without ``slot_fd``, by path."""
    if slot_fd is None:
        return path.resolve(strict=True), False, None
    found = os.stat(path.name, dir_fd=slot_fd, follow_symlinks=False)
    here = _held_path(slot_fd, path.parent.resolve())
    if not stat.S_ISLNK(found.st_mode):
        return here / path.name, True, None
    target = os.stat(path.name, dir_fd=slot_fd)
    link = os.readlink(path.name, dir_fd=slot_fd)
    real = (here / link).resolve(strict=True)
    return real, False, (target.st_dev, target.st_ino)


class PinnedKeyDir:
    """A key directory, its parent and its grandparent held open, so the key
    file, its role record and the issuer archives at all three levels are
    read from the same directories, however they are renamed meanwhile.
    Where the OS has no directory descriptors, or cannot open the key
    directory, each is read by path instead; an ancestor that cannot be
    opened is read by path, and the directories below it stay held."""

    def __init__(self, directory: Path, *, dir_fd: int | None = None) -> None:
        self.directory = Path(directory)
        #: An open descriptor of ``directory`` to hold (a copy of) instead.
        self._seed = dir_fd
        parent = self.directory.parent
        self.levels = (self.directory, parent, parent.parent)
        self.fds: tuple[int, ...] | None = None
        #: For each of ``fds``, whether it was opened search-only: one that
        #: was lists nothing and its records are read by name.
        self.search_only: tuple[bool, ...] = ()
        #: The key file last read, whose own role record is checked too.
        self.key_name = _KEY_NAME

    def __enter__(self) -> PinnedKeyDir:
        if not _DIR_FDS:
            return self
        try:
            if self._seed is not None:
                fds = [os.dup(self._seed)]
            else:
                fds = [_key_files._open_dir(self.directory)]
        except PermissionError:  # no search-only open here: read by path
            return self
        try:
            for _ in range(2):
                try:
                    fds.append(_key_files._open_dir("..", dir_fd=fds[-1]))
                except OSError:
                    # An ancestor that cannot be opened is read by path;
                    # the directory already held stays held.
                    break
            search_only = tuple(_key_files._search_only(fd) for fd in fds)
        except BaseException:
            with contextlib.suppress(OSError):  # the setup failure is raised
                _close_all(fds)
            raise
        self.fds = tuple(fds)
        self.search_only = search_only
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        fds, self.fds, self.search_only = self.fds or (), None, ()
        _close_all(fds)

    @property
    def dir_fd(self) -> int | None:
        """The key directory's descriptor while held open; ``None`` where it
        is read by path."""
        return self.fds[0] if self.fds else None

    def read_key(
        self,
        name: str,
        *,
        check_mode: Callable[[int], None] | None = None,
        expect: tuple[int, int] | None = None,
    ) -> tuple[bytes, int]:
        """The private key file ``name`` in the directory, and its mode,
        which ``check_mode`` sees before any of it is read. A file with
        another link raises :class:`HardLinkedKey`; one that is not the file
        ``expect`` (device, inode) names, ``OSError``."""
        self.key_name = name

        def check(st: os.stat_result) -> None:
            if expect is not None and (st.st_dev, st.st_ino) != expect:
                raise OSError(errno.ESTALE, "key file replaced meanwhile", name)
            if st.st_nlink > 1:  # Windows reports links too
                raise HardLinkedKey(
                    errno.EMLINK, "private key file has another hard link", name
                )
            if check_mode is not None:
                check_mode(st.st_mode)

        if self.fds is None:
            return _read_regular(self.directory / name, check_stat=check)
        return _read_regular(name, dir_fd=self.fds[0], check_stat=check)

    def check_role(
        self, key: Ed25519PrivateKey | Ed25519PublicKey, *, demo: bool
    ) -> None:
        """:func:`check_key_role` for the directory, read through the held
        descriptors: ``ValueError`` when its role records (the directory's
        and the key file's own) or an issuer archive at any level records
        ``key`` with the other role, or cannot be read."""
        if self.fds is None:
            check_key_role(
                key, demo=demo, key_dir=self.directory, pem_name=self.key_name
            )
            return
        public = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
        _check_role_records(
            public,
            self.directory,
            self.key_name,
            demo=demo,
            dir_fd=self.fds[0],
            search_only=self.search_only[0],
        )
        fingerprint = fingerprint_of(public)
        for level, data_dir in enumerate(self.levels):
            if level >= len(self.fds):  # an ancestor not held: by path
                recorded = _archived_role(data_dir, fingerprint)
            else:
                data = _read_issuer_at(self.fds[level], data_dir, fingerprint)
                recorded = (
                    None
                    if data is None
                    else _read_issuer(data_dir, fingerprint, data)[1]
                )
            _refuse_other_role(data_dir, fingerprint, recorded, demo)

    def check_siblings(
        self, key: Ed25519PrivateKey | Ed25519PublicKey, *, demo: bool
    ) -> None:
        """:meth:`check_role` for the other role's slot beside the
        directory, found through its parent and grandparent held open, never
        by a path that may name another directory now: ``demo/keys`` beside
        a ``keys``, and ``keys`` beside a ``demo``'s ``keys``. Each held
        ancestor is used on its own: ``demo/keys`` through a held parent
        even where the grandparent cannot be opened. Only a sibling whose
        ancestor is not held is found by path (:func:`_physical_siblings`)."""
        if self.fds is None or len(self.fds) < 2:
            for one in _physical_siblings((), (self.directory,)):
                check_key_role(key, demo=demo, key_dir=one)
            return
        here, parent = self.fds[:2]
        if not _entry_is(parent, "keys", here):
            return
        found: list[tuple[int, tuple[str, ...], Path]] = [
            (parent, (DEMO_KEY_DIR, "keys"), self.levels[1] / DEMO_KEY_DIR)
        ]
        if len(self.fds) > 2:
            if _entry_is(self.fds[2], DEMO_KEY_DIR, parent):
                found.append((self.fds[2], ("keys",), self.levels[2]))
        elif _named(self.levels[1], DEMO_KEY_DIR):  # grandparent not held
            check_key_role(key, demo=demo, key_dir=key_dir(self.levels[2]))
        for base, names, home in found:
            fd = _open_below(base, names, key_dir(home))
            if fd is None:
                continue
            try:
                with PinnedKeyDir(key_dir(home), dir_fd=fd) as other:
                    other.check_role(key, demo=demo)
            finally:
                os.close(fd)


def bind_key_role(
    directory: Path,
    key: Ed25519PrivateKey,
    *,
    demo: bool,
    extra_key_dirs: tuple[Path, ...] = (),
    pinned: PinnedKeyDir | None = None,
    slot_fd: int | None = None,
) -> None:
    """Bind ``key``, loaded from ``directory`` by
    :func:`load_or_create_private_key`, to one role inside its own key
    directory, so workers with different data dirs sharing it cannot give
    it opposite roles. A key an issuer archive beside or above ``directory``
    already records with the other role (one used before role records
    existed), or records in a way that cannot be read, is refused rather
    than given a new role. ``directory`` is checked as written and resolved,
    so ``.`` finds the same archive above it as its absolute path, and a
    ``keys`` reached through a symlink finds the archives on both sides.
    So are the directory the key was read from (``pinned``, held open since;
    without it, where ``ed25519.pem`` resolves now), the other role's slot
    beside each spelling (``demo/keys`` under a data dir, ``keys`` beside a
    ``demo`` one, so an alias of ``worker/demo`` checks ``worker/keys``),
    and each of ``extra_key_dirs``. The records about to be written must be
    absent or already name this key with this role. All of that is checked
    before anything is written: a refused key leaves no record anywhere.

    A key read through a symlink is bound in its target's directory first,
    so every slot that links to one key shares that one first binding (an
    ``ed25519.pem`` in ``ed25519.role.json``, any other key file in its own
    :func:`role_record_name`), written through the directory still held
    open; where that directory cannot take the record, the key is refused,
    and a record this bind already created is removed. The slot's own
    record is written through ``slot_fd``, the slot held open since before
    the key was read (or from now, without it). Publication holds a lock in
    the data dir of every slot written or checked, and in the key file's
    directory, so a key copied into two slots that see each other, or
    linked from two homes, gets one role."""
    spellings = _spellings(directory)
    slot = key_dir(spellings[-1]).resolve()
    if pinned is None:
        pem = (slot / _KEY_NAME).resolve()
        pem_dir, pem_name = pem.parent, pem.name
    else:
        pem_dir, pem_name = pinned.directory, pinned.key_name
    # A ``keys`` that is itself a symlink into another data dir, or an
    # ``ed25519.pem`` linked into another data dir's ``keys``, has that data
    # dir's other slot beside it too (``alias/keys`` or ``alias/keys/
    # ed25519.pem`` linked into ``worker/demo/keys`` checks ``worker/keys``).
    others = _physical_siblings(spellings, (slot, pem_dir))
    # The key file's own record wherever it is a different record from the
    # slot's (a key read through a symlink, or an ``ed25519.pem`` aliasing
    # another file beside it), written through the directory it was read
    # from where that is still held open.
    pinned_fd = pinned.dir_fd if pinned is not None else None
    with contextlib.ExitStack() as stack:
        # A slot held open by the caller stays the slot, even where the key
        # file's directory is now at the same path: two held directories are
        # two records (``_bind_records`` compares them by device and inode).
        if slot_fd is None:
            slot_fd = (
                pinned_fd if pem_dir == slot else _key_files._hold_dir(stack, slot)
            )
        _bind_records(
            key,
            demo=demo,
            slot=slot,
            slot_fd=slot_fd,
            target=(pem_dir, pem_name, pinned_fd),
            checked=(key_dir(spellings[0]), *others, *extra_key_dirs),
            pinned=pinned,
        )


def _physical_siblings(
    data_dirs: Iterable[Path], key_dirs: Iterable[Path] = ()
) -> list[Path]:
    """The other role's key slot beside each of ``data_dirs``, and beside
    the data dir of each of ``key_dirs`` that is a ``keys``: ``demo/keys``
    under a data dir, and ``keys`` beside one that is a ``demo``. A name
    spelled in another case is that name wherever it is the same directory
    (a volume that folds case)."""
    homes = (*data_dirs, *(one.parent for one in key_dirs if _named(one, "keys")))
    others: list[Path] = []
    for one in dict.fromkeys(homes):
        others.append(key_dir(one / DEMO_KEY_DIR))
        if _named(one, DEMO_KEY_DIR):
            others.append(key_dir(one.parent))
    return others


def _named(directory: Path, name: str) -> bool:
    """Whether ``directory`` is its parent's ``name``: so spelled, or
    spelled in another case and the same directory."""
    if directory.name == name:
        return True
    if directory.name.casefold() != name.casefold():
        return False
    try:
        return os.path.samefile(directory, directory.parent / name)
    except OSError:
        return False


def _bind_records(
    key: Ed25519PrivateKey | Ed25519PublicKey,
    *,
    demo: bool,
    slot: Path,
    slot_fd: int | None,
    target: tuple[Path, str, int | None] | None,
    checked: tuple[Path, ...],
    pinned: PinnedKeyDir | None,
    slot_record: str = _ROLE_NAME,
    target_record: str | None = None,
    target_optional: bool = False,
) -> None:
    """:func:`bind_key_role`'s check and publication: the slot's record
    ``slot_record`` (through ``slot_fd``) and, where it is another record,
    the key file's own in ``target`` (its directory, name and held
    descriptor; none for a key held in no file), named ``target_record``
    or else :func:`role_record_name`. Where ``target``'s directory takes no
    lock (read-only), its record is refused, or with ``target_optional``
    only checked, never written."""
    records: list[tuple[Path, int | None]] = [(slot / slot_record, slot_fd)]
    pem_dir, pem_name, pinned_fd = target or (None, _KEY_NAME, None)
    # The key file's directory is the slot only when both name one directory
    # by device and inode (through the descriptors held, where held): one
    # held open and since replaced by name is a directory of its own.
    same_dir = pem_dir is not None and _dir_identity(
        pem_dir, pinned_fd
    ) == _dir_identity(slot, slot_fd)
    if pem_dir is not None:
        name = target_record or role_record_name(pem_name, key)
        if not same_dir or name != slot_record:
            records.insert(0, (pem_dir / name, pinned_fd))
    public_raw = _public_raw(key)

    def unwritten(held: list[tuple[Path, int | None]]) -> list[tuple[Path, int | None]]:
        # The slot written to, held open, gets every check a checked slot
        # does (records named for the key and by earlier versions), not only
        # its own record's name: it may no longer be at ``slot``.
        if slot_fd is not None:
            _check_held_key_role(key, demo=demo, key_dir=slot, dir_fd=slot_fd)
        # Each checked slot through the descriptor its lock was taken in,
        # never by a path that may name a replacement now.
        for one, fd in held:
            if fd is None:
                check_key_role(key, demo=demo, key_dir=one)
            else:
                _check_held_key_role(key, demo=demo, key_dir=one, dir_fd=fd)
        if pinned is not None:
            pinned.check_role(key, demo=demo)
            pinned.check_siblings(key, demo=demo)
        elif pem_dir is not None:
            check_key_role(key, demo=demo, key_dir=pem_dir, pem_name=pem_name)
        missing = []
        for path, fd in records:
            data = _role_bytes(path, fd)
            if data is None:
                missing.append((path, fd))
            else:
                _check_role_record(path, public_raw, demo=demo, data=data)
        return missing

    # Every slot written or checked is locked, itself and its data dir, so
    # two binders whose slots see each other always share a lock, whatever
    # their directories are named, and a slot moved into another data dir
    # still shares its own; one not created yet holds no key. So is the key
    # file's directory wherever a record can be written there, so no binder
    # relies on a record another may still remove. The slot, its home and
    # the key file's directory are locked through the directories held
    # open, where records are written, however they are renamed. A
    # directory no binder can lock (read-only) is only ever read: a record
    # it lacks is never published there, even where the directory takes a
    # file but no lock (an ACL that denies only subdirectories).
    created: list[tuple[Path, int | None]] = []
    publish = functools.partial(
        _key_roles._publish_role_record, key=key, demo=demo, created=created
    )
    slot.parent.mkdir(parents=True, exist_ok=True)  # the home written to
    with contextlib.ExitStack() as stack:
        lock_dirs = [(slot.parent, _hold_parent(stack, slot_fd))]
        if slot_fd is not None or slot.is_dir():
            lock_dirs.append((slot, slot_fd))
        held: list[tuple[Path, int | None]] = []
        for one in dict.fromkeys(checked):
            # Held open before the locks are taken and closed only after
            # they are released (the stack unwinds in reverse), so a checked
            # slot renamed meanwhile is locked, checked and unlocked in
            # itself.
            fd = None
            if one.is_dir():
                fd = _key_files._hold_dir(stack, one)
                lock_dirs += [(one, fd), (one.parent, _hold_parent(stack, fd))]
            held.append((one, fd))
        if pem_dir is not None and not same_dir:
            # Locked wherever its lock can be made, never judged by an access
            # probe; one that cannot (read-only) is only read.
            lock_dirs.append((pem_dir, pinned_fd))
        locked = stack.enter_context(_role_locks(lock_dirs))
        # Read under the locks, so no binder relies on a record another
        # binder has published but may still remove.
        writable: list[tuple[Path, int | None]] = []
        for path, fd in unwritten(held):  # all refused before any is written
            if _dir_identity(path.parent, fd) in locked:
                writable.append((path, fd))
                continue
            denied = LockDirReadOnly(
                errno.EACCES, "no role lock can be held here", str(path.parent)
            )
            if (path, fd) == records[-1]:  # the slot's own record
                raise denied
            if target_optional:
                continue  # a read-only key file directory: checked only
            raise ValueError(
                f"{pem_dir} cannot record the role of the key it holds ({denied})"
            ) from denied
        try:
            for path, fd in writable:
                if (path, fd) == records[-1]:  # the slot's own record
                    publish(path, dir_fd=fd)
                    continue
                try:
                    publish(path, dir_fd=fd)
                except OSError as exc:
                    raise ValueError(
                        f"{pem_dir} cannot record the role of the key it holds ({exc})"
                    ) from exc
        except BaseException:
            # All or nothing: a record this bind created is removed when a
            # later one cannot be written.
            for path, fd in reversed(created):
                _unpublish(path, fd)
            raise


def bind_machine_role(
    public: Ed25519PublicKey,
    *,
    home: Path,
    pinned: PinnedKeyDir | None = None,
    checked: tuple[Path, ...] = (),
) -> None:
    """Bind ``public``, a Seal key configured outside ``home`` (a key file,
    keychain item or token), to the machine role before it signs: a record
    named for the key itself (``key-<fingerprint>.role.json``, never
    another key's) in ``home``'s key slot, and beside the key file in
    ``pinned`` (held open since the key was read) wherever that directory
    can take one, checked
    and published under the role locks a demo bind takes, with ``checked``
    and ``pinned``'s other slot checked under them too. A demo slot given
    the same key later is then refused. A directory that is read-only is
    only checked: the bind succeeds wherever nothing records the key as a
    demo key once the Seal home's record is there; a Seal home that lacks
    it and cannot take it (read-only) refuses the key (``PermissionError``),
    and a record already written beside the key file is removed, so a key
    is never returned with its machine role recorded nowhere."""
    slot = key_dir(_logical_path(Path(home)).resolve())
    try:
        slot.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        if exc.errno not in _READ_ONLY:
            raise
    target = None
    if pinned is not None:
        target = (pinned.directory, pinned.key_name, pinned.dir_fd)
    with contextlib.ExitStack() as stack:
        if not slot.is_dir():  # a read-only home with no key slot at all
            for one in dict.fromkeys(checked):
                check_key_role(public, demo=False, key_dir=one)
            raise PermissionError(
                errno.EACCES,
                "the Seal home cannot record the key's machine role",
                str(slot),
            )
        _bind_records(
            public,
            demo=False,
            slot=slot,
            slot_fd=_key_files._hold_dir(stack, slot),
            target=target,
            checked=(slot, *checked),
            pinned=pinned,
            slot_record=_key_record_name(public),
            target_record=_key_record_name(public),
            target_optional=True,
        )


@contextlib.contextmanager
def _role_locks(
    homes: Iterable[tuple[Path, int | None]],
) -> Iterator[frozenset[tuple[object, ...]]]:
    """Hold each directory's role lock once, in one order, so binders never
    deadlock: two spellings of one directory (another case, a symlink) are
    one directory, by its device and inode, locked through its open
    descriptor wherever one is given for it (:func:`_held_role_lock`). A
    directory where the lock cannot be created (:class:`LockDirReadOnly`)
    is not locked, and only read: given the identities
    (:func:`_dir_identity`) of the directories locked, a caller writes in
    no other. Any other failure, a lock already there that cannot be
    inspected included, stops the bind."""
    unique: dict[tuple[object, ...], tuple[Path, int | None]] = {}
    for home, fd in homes:
        home = home.resolve()
        identity = _dir_identity(home, fd)
        if fd is not None or identity not in unique:
            unique[identity] = (home, fd)
    locked: set[tuple[object, ...]] = set()
    with contextlib.ExitStack() as stack:
        for identity, (home, fd) in sorted(
            unique.items(), key=lambda item: str(item[0])
        ):
            with contextlib.suppress(LockDirReadOnly):
                stack.enter_context(_held_role_lock(home, fd))
                locked.add(identity)
        yield frozenset(locked)


@contextlib.contextmanager
def _held_role_lock(home: Path, dir_fd: int | None) -> Iterator[None]:
    """Hold the role lock in ``home``; with ``dir_fd``, made, checked and
    removed by name in that open directory, so it stays in that directory
    and is released there however it is renamed, before, while or after it
    is held."""
    where = home if dir_fd is None else _held_path(dir_fd, home)  # for messages
    with _owned_dir_lock(where / _ROLE_LOCK_NAME, dir_fd=dir_fd):
        yield


def _check_held_key_role(
    key: Ed25519PrivateKey | Ed25519PublicKey,
    *,
    demo: bool,
    key_dir: Path,
    dir_fd: int,
) -> None:
    """:func:`check_key_role` for ``key_dir`` held open as ``dir_fd``: its
    role records, and the issuer archives in it, its parent and its
    grandparent, read through that descriptor and the ancestors opened from
    it, so the directory checked is the one held, however it is renamed;
    the archives beside each other spelling of ``key_dir`` by path too."""
    with PinnedKeyDir(key_dir, dir_fd=dir_fd) as pinned:
        pinned.check_role(key, demo=demo)
    public = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    fingerprint = fingerprint_of(public)
    dirs = (p for d in _spellings(key_dir) for p in (d, d.parent, d.parent.parent))
    for data_dir in dict.fromkeys(dirs):
        _refuse_other_role(
            data_dir, fingerprint, _archived_role(data_dir, fingerprint), demo
        )


def check_key_role(
    key: Ed25519PrivateKey | Ed25519PublicKey,
    *,
    demo: bool,
    key_dir: Path,
    archives: tuple[Path, ...] = (),
    pem_name: str = _KEY_NAME,
) -> None:
    """Refuse ``key`` for this role, writing nothing, when the role record
    in ``key_dir`` (or the key file ``pem_name``'s own) or an issuer archive in ``key_dir``, its parent, its
    grandparent (the data dir's parent, where a demo key's worker archives
    it), or any of ``archives`` records it with the other role, or cannot be
    read. Only a record that is not there at all is no record. A role record
    in ``key_dir`` that reads cleanly and names another key is that slot's
    key, not this one. Each directory is checked as written and resolved,
    with the same ancestors on both sides of a symlink."""
    public = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    _check_role_records(public, Path(key_dir).resolve(), pem_name, demo=demo)
    fingerprint = fingerprint_of(public)
    dirs = (
        *(p for d in _spellings(key_dir) for p in (d, d.parent, d.parent.parent)),
        *(s for a in archives for s in _spellings(a)),
    )
    for data_dir in dict.fromkeys(dirs):
        _refuse_other_role(
            data_dir, fingerprint, _archived_role(data_dir, fingerprint), demo
        )


def load_or_create_token(data_dir: Path, explicit: str | None = None) -> str:
    """Return the local bearer token, generating it on first start."""

    if explicit:
        token = explicit.strip()
        if not token:
            raise ValueError("explicit Execute token must not be empty")
        return token
    path = data_dir / "token"
    if path.is_file():
        token = path.read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError(f"execute-ref token file is empty: {path}")
        return token
    token = os.urandom(24).hex()
    data_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, (token + "\n").encode("utf-8"), mode=0o600)
    return token


# Every name here and in the parts, so existing imports of any keep working.
__all__ = [
    "_acquire_owned_dir",
    "archived_issuer",
    "_archived_role",
    "_atomic_write",
    "_atomic_write_at",
    "_Bind",
    "bind_key_role",
    "bind_machine_role",
    "_bind_records",
    "_break_held_legacy_lock",
    "_break_held_stale_lock",
    "_break_legacy_lock",
    "_break_stale_lock",
    "_check_held_key_role",
    "check_key_role",
    "_check_role_record",
    "_check_role_records",
    "check_role_slot",
    "_clear_dead_staging",
    "_clear_dead_staging_beside",
    "_clear_dead_stagings",
    "_close_all",
    "_delete_by_handle",
    "DEMO_KEY_DIR",
    "_DIR_FDS",
    "_dir_identity",
    "_DirPin",
    "_discard_staging",
    "_entry_is",
    "_fd_path",
    "fingerprint_of",
    "_first_use_lock",
    "HardLinkedKey",
    "_held_path",
    "_held_role_lock",
    "_held_where_read_only",
    "_hold_dir",
    "_hold_parent",
    "_install_lock",
    "_issuer_path",
    "ISSUERS_DIR",
    "key_dir",
    "_key_in_slot",
    "_KEY_NAME",
    "_key_record_name",
    "_LEGACY_PID",
    "_lexists_at",
    "_LINK_AT",
    "_list_records",
    "_load",
    "_load_or_create",
    "load_or_create_private_key",
    "load_or_create_token",
    "_Lock",
    "_LOCK_AT",
    "_LOCK_NAME",
    "LockDirReadOnly",
    "_logical_path",
    "_named",
    "_names_another_key",
    "_no_duplicate_keys",
    "_NO_EXCLUSIVE_RENAME",
    "NotRegularFile",
    "_open_below",
    "_open_dir",
    "_open_lock_file",
    "_open_pinned_dir",
    "_owned_dir_lock",
    "_OWNER_PREFIX",
    "_P",
    "_physical_siblings",
    "_pid_alive",
    "_PIN_DENIES_DELETE",
    "_PIN_WAIT_S",
    "PinnedKeyDir",
    "_PLACEHOLDER_SENTINEL",
    "_PLACEHOLDERS",
    "_pub_line",
    "_PUB_NAME",
    "_public_raw",
    "_publish_dir_lock",
    "_publish_exclusive",
    "_publish_exclusive_at",
    "_publish_role_record",
    "_READ_FLAGS",
    "_read_issuer",
    "_read_issuer_at",
    "_READ_ONLY",
    "_read_record",
    "_read_record_bytes",
    "_read_regular",
    "_read_regular_bytes",
    "_read_role_record",
    "_refuse_other_role",
    "_reject_json_constant",
    "_release_owned_dir",
    "remember_issuer",
    "_rename_noreplace",
    "_rename_noreplace_at",
    "_role_binding",
    "ROLE_BINDING_SCHEMA",
    "_role_bytes",
    "_ROLE_LOCK_NAME",
    "_role_locks",
    "_ROLE_NAME",
    "_role_names",
    "role_record_name",
    "_same_file",
    "_SEARCH_FLAG",
    "_search_only",
    "sign_bytes",
    "sign_role_binding",
    "_spellings",
    "_STAGING_SUFFIX",
    "_STALE_PUBLISH_LOCK_S",
    "_T",
    "_THREAD_LOCKS",
    "_THREAD_LOCKS_GUARD",
    "_unpublish",
    "_UNREADABLE_LOCK_WAIT_S",
    "verify_role_binding",
    "verify_signature",
    "_walk_start",
    "_with_public_half",
    "_write_new",
    "_write_new_at",
]
