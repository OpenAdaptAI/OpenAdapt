"""The run folder's receipt lock, pinned directories and in-run file writes.

Part of :mod:`openadapt_flow.receipt_record`, which re-exports every name here.
"""

from __future__ import annotations

import errno
import os
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Iterator,
    Optional,
)

if TYPE_CHECKING:
    pass


class ReceiptRecordError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


#: The receipt locks this thread holds (run identity to depth and the
#: physical run the outermost hold pinned).
_HELD = threading.local()


def _forget_inherited_holds() -> None:
    """In a child just forked: forget the parent's receipt-lock holds (the
    lock descriptors themselves are closed by
    :func:`~.sealed_maintenance._drop_inherited_locks`)."""
    _HELD.__dict__.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_inherited_holds)


def _held() -> dict[Any, list[Any]]:
    """This thread's receipt-lock holds in this process alone: a child
    forked inside a hold inherits the thread's table, never its holds (it
    waits for the lock like any other process)."""
    tables: dict[int, dict[Any, list[Any]]] = _HELD.__dict__.setdefault("depth", {})
    return tables.setdefault(os.getpid(), {})


#: A plaintext run's receipt lock, inside the run directory itself.
LOCK_FILE = ".receipt.lock"


@contextmanager
def receipt_lock(run_dir: Path) -> Iterator[Path]:
    """The one per-run lock the receipt writer and
    :func:`~openadapt_flow.offline_seal.seal_run` both hold, so a receipt and
    a Seal are never published on one run by two signers at once.

    Gives the physical run directory it pinned: every read and write under
    the hold goes through it, never through the caller's name for the run,
    which may be a link retargeted at another run meanwhile. The caller's
    name is checked first as it was given (a symbolic link, junction or
    ``..`` inside a sealed set refuses, :class:`~.sealed_set.SealedSetError`),
    never after resolving it, which would erase the step that leaves the set.
    On POSIX the run directory is held open for the whole hold, and
    :func:`publish_file` writes through that handle: a run renamed away and
    replaced at its name meanwhile is never written into.

    A plaintext run's lock is :data:`LOCK_FILE` inside the run, so only the
    run directory need be writable (a read-only parent, a mount point); an
    encrypted run's is the file beside it
    (:func:`~.sealed_maintenance.run_lock_path`), never a file of its sealed
    set. Either is derived from the run alone, so two processes with
    different ``OPENADAPT_SEALED_LOCK_DIR``, at-rest homes, ``TMPDIR`` or
    ``HOME`` take the same one, on Windows too. Reentrant in one thread, by
    the run's device and inode (any spelling of it, another case on a
    case-insensitive disk included) or the physical path it pinned: a caller
    that holds it across a state change and the report it publishes (an
    attended rejection) saves that report under the same hold."""
    from openadapt_flow import sealed_set

    # The name is checked against sealed sets as given, before any
    # resolution and before reentry: a held run is never reached by a name
    # that leaves a set.
    sealed_set.sealed_root(Path(run_dir) / LOCK_FILE)
    # A run this thread holds is found by what the name given reaches on
    # disk (its device and inode, the kernel resolving every link and
    # ``..`` in turn), never by a lexical spelling; a name a hold was taken
    # or reentered by that now reaches another directory refuses
    # (``run_replaced``) while that context is active.
    entry = _reentered(Path(run_dir))
    if entry is not None:
        # The path given back is the hold's: it must still name the run held
        # (renamed away and another put at its name refuses, ``run_replaced``).
        _check_pinned(entry[1], entry[2], entry[5])
        spelling = _spelling(Path(run_dir))
        bound = spelling not in entry[4]
        entry[4].add(spelling)
        entry[0] += 1
        try:
            yield entry[1]
        finally:
            entry[0] -= 1
            if bound:
                entry[4].discard(spelling)
        return
    pinned = Path(os.path.realpath(os.fspath(run_dir)))
    held = _held()
    # Sealed or plaintext is decided once, on the directory the handle
    # holds, and the lock is chosen by it: a name switched between a sealed
    # run and a plaintext directory meanwhile refuses, and every locked
    # write reads the mode from the hold, never re-classified.
    late: list[Callable[[], Optional[int]]] = []
    with _pin_directory(pinned, late) as handle:
        # The identity taken now is the hold's: every later check (before
        # the lock file is made, after locking, on reentry) compares the
        # name against it, never against a fresh look at the pinned path
        # (which, without a handle, is whatever is at that name now).
        key = _run_identity(pinned, handle)
        if late and not isinstance(key, tuple):
            # Still missing when identified; one there now (a sealed run
            # renamed into place included) is pinned and identified through
            # its handle below, never held by its name alone.
            key = _run_identity(pinned)
        if late and isinstance(key, tuple):
            # Made after the first pin found nothing: pinned now (on POSIX
            # its handle is the hold's), and checked to be the run
            # identified, before anything else (``run_replaced``).
            handle = late[0]()
            if _run_identity(pinned, handle) != key:
                raise ReceiptRecordError(
                    "run_replaced", f"{pinned} changed before it was pinned"
                )
            _check_pinned(pinned, handle, key)
        sealed = _classify_pinned(pinned, handle, key)
        if late and sealed and not isinstance(key, tuple):
            # A sealed run that arrived after both looks found nothing is
            # never held by its name alone: pinned through its handle now
            # and checked to be the run identified, or refused.
            key = _run_identity(pinned)
            if not isinstance(key, tuple):
                raise ReceiptRecordError(
                    "run_replaced", f"{pinned} came and went before it was pinned"
                )
            handle = late[0]()
            if _run_identity(pinned, handle) != key:
                raise ReceiptRecordError(
                    "run_replaced", f"{pinned} changed before it was pinned"
                )
            sealed = _classify_pinned(pinned, handle, key)
        with _take_receipt_lock(pinned, sealed, handle, key):
            if _classify_pinned(pinned, handle, key) != sealed:
                raise ReceiptRecordError(
                    "run_replaced", f"{pinned} changed sealed or plaintext"
                )
            if not isinstance(key, tuple) and os.path.lexists(pinned):
                # Held as missing: a run there now arrived unpinned.
                raise ReceiptRecordError(
                    "run_replaced", f"{pinned} arrived after it was locked"
                )
            held[key] = [1, pinned, handle, sealed, {_spelling(Path(run_dir))}, key]
            try:
                yield pinned
            finally:
                del held[key]


def _spelling(given: Path) -> str:
    """``given`` as the caller spelled it, made absolute but never collapsed
    (``link/..`` is not ``.`` when ``link`` is a link)."""
    raw = os.fspath(given)
    return os.path.normcase(
        raw if os.path.isabs(raw) else os.path.join(os.getcwd(), raw)
    )


def _classify_pinned(pinned: Path, handle: Optional[int], identity: Any = None) -> bool:
    """Whether the run the handle holds (without one, the run whose device
    and inode are ``identity``) is written through a sealed set, classified
    by its name and checked, before and after, to be about that very
    directory (``run_replaced`` once the name is another)."""
    from openadapt_flow import sealed_set

    _check_pinned(pinned, handle, identity)
    sealed = sealed_set.is_sealed_path(pinned) or bool(sealed_set.active_writer(pinned))
    _check_pinned(pinned, handle, identity)
    return sealed


def _reentered(given: Path) -> Optional[list[Any]]:
    """This thread's hold on the directory ``given`` reaches on disk (its
    device and inode, matched against each hold's open handle), else None.
    A name a hold was taken by, or the run it pinned, that now reaches
    another directory (a parent or the run retargeted, the run renamed
    away) refuses (``run_replaced``), never locked as that other run."""
    held = _held()
    if not held:
        return None
    try:
        found: Optional[os.stat_result] = os.stat(given)
    except OSError:
        found = None
    reached = None if found is None else (found.st_dev, found.st_ino)
    spelling = _spelling(given)
    # A name a hold was taken by stays bound to that hold: reaching another
    # run (another held one included) refuses, never re-enters it.
    for entry in held.values():
        if spelling in entry[4] or spelling == _spelling(entry[1]):
            if reached is None or entry[5] != reached:
                raise ReceiptRecordError(
                    "run_replaced", f"{given} is no longer the run directory locked"
                )
            return entry
    for entry in held.values():
        if reached is not None and entry[5] == reached:
            return entry
    return None


def _held_at(pinned: Path) -> Optional[list[Any]]:
    """This thread's hold whose pinned run is ``pinned`` (by path: the run
    may have been renamed away, and its name now another directory)."""
    held = _held()
    return next((e for e in held.values() if e[1] == pinned), None)


@contextmanager
def _pin_directory(
    run: Path, late: Optional[list[Callable[[], Optional[int]]]] = None
) -> Iterator[Optional[int]]:
    """An open handle on the run directory ``run`` (POSIX; None elsewhere,
    or when it isn't there yet), never through a link. On Windows the run
    is held open instead without delete sharing
    (:func:`~.private_file.pin_windows_directory`), so it can't be renamed
    away or replaced for the whole hold; that handle is no ``dir_fd``, so
    None is given. A run not there yet puts in ``late`` the call that pins
    it for the rest of the context once it is, and gives its handle (one
    that is gone again, or can't be pinned, refuses ``run_replaced`` on
    either platform)."""
    from openadapt_flow.private_file import _windows

    with ExitStack() as stack:
        found, handle = _pin_once(run, stack)
        if not found and late is not None:

            def pin_now() -> Optional[int]:
                try:
                    again, pinned = _pin_once(run, stack)
                except OSError as exc:  # PrivateFileError, a link, no directory
                    raise ReceiptRecordError(
                        "run_replaced", f"{run} can't be pinned: {exc}"
                    ) from exc
                if not again:
                    raise ReceiptRecordError(
                        "run_replaced", f"{run} is gone before it was pinned"
                    )
                return pinned

            late.append(pin_now)
        yield None if _windows() else handle


def _pin_once(run: Path, stack: ExitStack) -> tuple[bool, Optional[int]]:
    """Pin ``run`` for the rest of ``stack`` (:func:`_pin_directory`):
    whether it was there, and its POSIX handle."""
    from openadapt_flow.private_file import _windows, pin_windows_directory

    if _windows():
        return bool(stack.enter_context(pin_windows_directory(run))), None
    directory = getattr(os, "O_DIRECTORY", 0)
    if os.name != "posix" or not directory:
        return True, None
    try:
        handle = os.open(run, os.O_RDONLY | directory | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return False, None
    stack.callback(os.close, handle)
    return True, handle


def _check_pinned(run: Path, handle: Optional[int], identity: Any = None) -> None:
    """Refuse (``run_replaced``) when ``run`` no longer names the directory
    the hold pinned: it was renamed away and another put at its name.
    Without a handle (Windows) ``run`` is checked against the device and
    inode the hold took, ``identity``, when it has one."""
    if handle is None and not isinstance(identity, tuple):
        return
    try:
        found = os.stat(run)
        if handle is None:
            same = (found.st_dev, found.st_ino) == identity
        else:
            same = os.path.samestat(found, os.fstat(handle))
    except OSError:
        same = False
    if not same:
        raise ReceiptRecordError(
            "run_replaced", f"{run} is no longer the run directory locked"
        )


def held_directory(run: Path) -> Optional[int]:
    """The open handle this thread's :func:`receipt_lock` holds on ``run``
    (the physical run it gave), else None; refused (``run_replaced``) once
    ``run`` names another directory, so nothing is classified, read or
    written by a name that has left the run. A write through the handle
    still lands in the run held, never in a replacement, if the run is
    replaced after this check."""
    entry = _held_at(Path(run))
    if entry is None:
        return None
    _check_pinned(Path(run), entry[2], entry[5])
    return entry[2]


def held_sealed(run: Path) -> bool:
    """Whether the run ``run`` is written through its sealed set: as bound
    when this thread's :func:`receipt_lock` took it (checked first to still
    be the run held), else classified now."""
    from openadapt_flow import sealed_set

    entry = _held_at(Path(run))
    if entry is None:
        return sealed_set.is_sealed_path(Path(run))
    _check_pinned(Path(run), entry[2], entry[5])
    return bool(entry[3])


def publish_file(
    path: Path,
    data: bytes,
    *,
    mode: int = 0o600,
    overwrite: bool = True,
    before_replace: Optional[Callable[[], None]] = None,
    expected: Optional[bytes] = None,
    exchange: Optional[Callable[[str, Optional[int]], None]] = None,
    after_replace: Optional[Callable[[], None]] = None,
) -> bool:
    """Publish ``data`` as ``path``, a file of a run, whole or not at all
    (:func:`~.private_file.write_private_atomically`): through the run's
    sealed set when it is encrypted, once the run is checked to be the one
    locked; in plaintext through the handle :func:`receipt_lock` holds on
    it, so a run renamed away and replaced meanwhile is never written into.
    With ``overwrite=False`` an existing file is kept (False), checked as
    the bytes take the name (in a sealed run inside the writer's own
    mutation-lock hold), never by a look before it.
    ``before_replace`` runs right before the bytes take the name (staged and
    fsynced first in plaintext; inside the sealed writer's mutation lock,
    right before the file and index are committed, when encrypted); when it
    raises, nothing is published.

    Encrypted, the set's directory must still be the run this thread's
    :func:`receipt_lock` holds, checked inside the writer's hold before
    anything is staged and again right before the index is written
    (``run_replaced``: nothing is written into a run put at its name), and
    ``expected`` replaces only a file still holding exactly those bytes
    (False otherwise). In plaintext ``exchange`` swaps the bytes in and
    checks the file displaced, swapping it back when the check raises
    (nothing is replaced where there is no swap); ``after_replace`` checks
    something else once the bytes take the name by a swap, swapped back
    when it raises (nothing is replaced where there is no swap either)
    (:func:`~.private_file.write_private_atomically`)."""
    from openadapt_flow import sealed_set
    from openadapt_flow.private_file import write_private_atomically

    handle = held_directory(path.parent)
    if held_sealed(path.parent):
        entry = _held_at(path.parent)
        identity = entry[5] if entry is not None else None
        root_identity, check, parent_identity = _sealed_pins(
            path,
            identity if isinstance(identity, tuple) else None,
            handle,
            before_replace,
        )
        # Never plaintext; the checks run inside the set's mutation lock.
        try:
            return sealed_set.write_bytes(
                path,
                data,
                sealed_only=True,
                before_replace=check,
                overwrite=overwrite,
                expected=expected,
                root_identity=root_identity,
                parent_identity=parent_identity,
            )
        except sealed_set.SealedSetReplaced as exc:
            raise ReceiptRecordError("run_replaced", str(exc)) from exc
    if expected is not None:
        raise ValueError("expected bytes are checked in an encrypted run only")
    return write_private_atomically(
        path.parent,
        path.name,
        data,
        dir_fd=handle,
        mode=mode,
        overwrite=overwrite,
        before_replace=before_replace,
        exchange=exchange,
        after_replace=after_replace,
    )


def _sealed_pins(
    path: Path,
    identity: Optional[tuple[int, int]],
    handle: Optional[int],
    before: Optional[Callable[[], None]],
) -> tuple[
    Optional[tuple[int, int]],
    Optional[Callable[[], None]],
    Optional[tuple[int, int]],
]:
    """The identity the sealed set holding ``path`` is checked against, the
    check to run in its writer's hold, and the identity ``path``'s own
    directory is checked against, for a run (``path.parent``) pinned with
    ``identity``: the run's when the run is the set's own directory; when
    the run lies inside the set (a bundle's qualification report), the
    set's directory's own identity, the run checked against its pin now
    and again in the hold (``run_replaced``), and the run's pin for the
    directory the writer writes into through its handle."""
    from openadapt_flow import sealed_set

    if identity is None:
        return None, before, None
    root, rel = sealed_set._locate(path)
    if root is None or "/" not in rel:
        return identity, before, None
    run = path.parent
    _check_pinned(run, handle, identity)
    try:
        found = os.lstat(root)
    except OSError as exc:
        raise ReceiptRecordError("run_replaced", f"{root} is gone: {exc}") from exc

    def check() -> None:
        _check_pinned(run, handle, identity)
        if before is not None:
            before()

    return (found.st_dev, found.st_ino), check, identity


def rename_in_run(run: Path, source: str, target: str) -> None:
    """Rename ``source`` to ``target`` in the plaintext run ``run`` (no
    subdirectory) through the handle :func:`receipt_lock` holds on it."""
    handle = held_directory(run)
    if handle is None:
        os.replace(run / source, run / target)
        return
    os.replace(source, target, src_dir_fd=handle, dst_dir_fd=handle)


def unlink_in_run(path: Path) -> None:
    """Remove ``path``, a file of a plaintext run, if it is there, through
    the handle :func:`receipt_lock` holds on the run."""
    handle = held_directory(path.parent)
    try:
        if handle is None:
            os.unlink(path)
        else:
            os.unlink(path.name, dir_fd=handle)
    except FileNotFoundError:
        pass


def _run_identity(run: Path, handle: Optional[int] = None) -> Any:
    """``run``'s device and inode (through ``handle`` when given) while it
    exists, else its case-folded path."""
    try:
        found = os.stat(run) if handle is None else os.fstat(handle)
    except OSError:
        return os.path.normcase(os.fspath(run))
    return (found.st_dev, found.st_ino)


@contextmanager
def _take_receipt_lock(
    run: Path, sealed: bool, handle: Optional[int] = None, identity: Any = None
) -> Iterator[None]:
    from openadapt_flow import sealed_set
    from openadapt_flow.sealed_maintenance import file_lock, mutation_lock

    # An encrypted run's writes go through its sealed writer, which takes the
    # set's own lock per write: receipts serialize on the side lock alone. A
    # plaintext run's is taken with it (whose directory lock is POSIX only).
    # ``sealed`` is the hold's own classification, never taken again here.
    # The plaintext lock file is made through the held handle, never by the
    # run's name: a sealed set put at that name meanwhile gets no file.
    if sealed:
        with sealed_set.side_lock(run, "receipt"):
            yield
        return
    if handle is None and not isinstance(identity, tuple):
        # The run was not there when the hold looked: no lock file is made in
        # a directory that arrived unidentified (and, on Windows, unpinned).
        raise FileNotFoundError(errno.ENOENT, "the run directory is not there", run)
    if handle is None and _classify_pinned(run, None, identity):
        # No handle to make it through (Windows, where the run is pinned
        # against renames instead): the name is checked to still be the
        # plaintext run classified right before the lock file is made by it.
        raise ReceiptRecordError("run_replaced", f"{run} changed sealed or plaintext")
    with file_lock(run / LOCK_FILE, dir_fd=handle), mutation_lock(run):
        yield


def save_report_bytes(run: Path, path: Path, payload: bytes) -> None:
    """Write ``payload`` as ``path``, a report in ``run`` (``RunReport.save``),
    under :func:`receipt_lock`: a Seal or receipt reads, signs and publishes
    under it too, so a report saved meanwhile (a replay into the same folder)
    waits, and what they signed is still ``report.json`` when they publish.
    The run's name is checked against sealed sets before the run directory
    is made, so a link or ``..`` out of one never makes a plaintext one."""
    from openadapt_flow import report_writes, sealed_set

    sealed_set.sealed_root(Path(run) / LOCK_FILE)
    Path(run).mkdir(parents=True, exist_ok=True)
    with receipt_lock(run) as pinned:
        path = pinned / path.name
        if held_sealed(pinned):  # as bound by the hold, never re-classified
            publish_file(path, payload)  # the run of a sealed bundle
        else:
            report_writes.write_atomically(pinned, path, payload)
        # Once on disk, keyed by the directory held: signed later only if ours.
        report_writes.note(pinned, payload)


def read_in_run(path: Path) -> bytes:
    """``path``, a file of a run, read through its sealed set when the run
    is encrypted (as the hold bound it), else from a regular file only,
    without following a link or blocking, through the handle
    :func:`receipt_lock` holds on the run when this thread holds it."""
    return read_in_run_with_stat(path)[0]


def read_in_run_with_stat(path: Path) -> tuple[bytes, Optional[os.stat_result]]:
    """:func:`read_in_run`, and in plaintext the file as the descriptor
    that read it saw it (None encrypted): the identity of the very bytes
    read, never of a file renamed over ``path`` since."""
    from openadapt_flow import sealed_set
    from openadapt_flow.private_file import read_regular_file_with_stat

    if held_sealed(path.parent):
        return sealed_set.read_bytes(path), None
    handle = held_directory(path.parent)
    if handle is None:
        return read_regular_file_with_stat(path)
    return read_regular_file_with_stat(Path(path.name), dir_fd=handle)
