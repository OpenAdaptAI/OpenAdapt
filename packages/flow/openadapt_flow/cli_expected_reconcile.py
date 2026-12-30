"""CLI: ``openadapt-flow expected-reconcile`` -- did everything that arrived
get done? See ``docs/EXPECTED_WORK.md``.

    openadapt-flow expected-reconcile --spec intake.yaml \\
        --arrivals arrivals.jsonl --destination export.json \\
        --out-json report.json --out-html report.html

Only reads the destination export. Exit 0 when nothing is overdue, needs
review or was falsely called done; 1 when something is; 3 when the spec or an
input can't be used (no report is written then). An empty arrival list is
unusable input, not a clean result.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import hashlib
import os
import shutil
import sys
import tempfile
import unicodedata
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows path
    fcntl = None  # type: ignore[assignment]


def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser(
        "expected-reconcile",
        allow_abbrev=False,
        help="Account for every item in an arrival list against the "
        "destination's records, including work that never started; read-only",
    )
    p.add_argument(
        "--spec", required=True, help="an openadapt.expected-work/v1 YAML or JSON"
    )
    p.add_argument(
        "--arrivals", required=True, help="everything that arrived: JSON or JSON Lines"
    )
    p.add_argument(
        "--destination",
        required=True,
        help="a read-only export of the destination's records: JSON or JSON Lines",
    )
    p.add_argument(
        "--worker-log",
        help="what workers said they did: JSON or JSON Lines. Compared "
        "afterwards; it never changes an item's result",
    )
    p.add_argument("--now", help="judge deadlines at this ISO 8601 time")
    p.add_argument(
        "--sample-size",
        type=int,
        default=22,
        help="confirmed items to pick for a person to check (default: 22)",
    )
    p.add_argument(
        "--seed", type=int, default=0, help="seed for picking them (default: 0)"
    )
    p.add_argument("--out-json", help="write the report as JSON here")
    p.add_argument("--out-html", help="write the report as one HTML file here")
    p.set_defaults(func=cmd_expected_reconcile)


def _temporary(path: Path) -> Path:
    """An empty file beside ``path``, 0600: reports hold record values."""

    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    os.close(fd)
    return Path(name)


@contextlib.contextmanager
def _publish_lock(paths: dict[Path, str]) -> Iterator[None]:
    """Serialize multi-file report publication with OS kernel locks.

    On POSIX, deduplicates and orders output parent directories by
    ``(st_dev, st_ino)`` and locks each via ``fcntl.flock``: creates zero
    files, avoids self-deadlock on case-insensitive directory aliases
    (``reports/`` vs ``REPORTS/``), ignores ``TMPDIR``, and auto-releases on
    crash. On Windows, uses a kernel named mutex (``CreateMutexW``) keyed by
    case-normalized resolved directories (zero files, auto-released on crash).
    """

    if len(paths) <= 1:
        yield
        return
    if fcntl is not None:
        by_inode: dict[tuple[int, int], Path] = {}
        for p in paths:
            directory = p.parent.resolve()
            st = os.stat(directory)
            key = (int(st.st_dev), int(st.st_ino))
            by_inode.setdefault(key, directory)
        fds: list[int] = []
        try:
            for key in sorted(by_inode):
                fd = os.open(str(by_inode[key]), os.O_RDONLY)
                fds.append(fd)
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            for fd in reversed(fds):
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
        return
    windll = getattr(ctypes, "windll", None)
    if windll is not None:  # pragma: no cover - Windows path
        keys: set[str] = set()
        for p in paths:
            directory = p.parent.resolve()
            st = os.stat(directory)
            if int(st.st_ino) != 0:
                keys.add(f"ino:{int(st.st_dev)}:{int(st.st_ino)}")
            else:
                keys.add(f"path:{os.path.normcase(str(directory))}")
        kernel32 = windll.kernel32
        acquired: list[int] = []
        try:
            for key in sorted(keys):
                digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
                handle = int(
                    kernel32.CreateMutexW(
                        None, False, f"Global\\OpenAdaptExpectedReconcile_{digest}"
                    )
                )
                if not handle:
                    raise OSError(f"CreateMutexW failed for {key}")
                wait_rc = int(kernel32.WaitForSingleObject(handle, 0xFFFFFFFF))
                if wait_rc not in (0x00000000, 0x00000080):  # OBJECT_0 or ABANDONED
                    kernel32.CloseHandle(handle)
                    raise OSError(f"WaitForSingleObject failed: {wait_rc}")
                acquired.append(handle)
            yield
        finally:
            for handle in reversed(acquired):
                try:
                    kernel32.ReleaseMutex(handle)
                finally:
                    kernel32.CloseHandle(handle)
        return
    raise OSError("no supported OS lock available for multi-file report publication")


def _publish(texts: dict[Path, str]) -> None:
    """Write every file in full beside its target, then replace the targets.
    If one can't be replaced, those already replaced get their old content
    back, so the two reports never come from different runs."""

    staged: dict[Path, Path] = {}
    backups: dict[Path, Path] = {}
    published: list[Path] = []
    keep: set[Path] = set()
    had_error = False
    with _publish_lock(texts):
        try:
            for path, text in texts.items():
                staged[path] = _temporary(path)
                with open(
                    staged[path], "w", encoding="utf-8", errors="backslashreplace"
                ) as handle:
                    handle.write(text)
            for path in texts:
                if len(texts) > 1 and path.exists():
                    backups[path] = _temporary(path)
                    shutil.copy2(path, backups[path])
            try:
                for path in texts:
                    for prev in published:
                        try:
                            collides = os.path.samefile(path, prev)
                        except FileNotFoundError:
                            collides = False
                        if collides:
                            raise ValueError(
                                f"{path} is already an input or the other report"
                            )
                    os.replace(staged[path], path)
                    published.append(path)
            except BaseException as exc:
                had_error = True
                for path in published:
                    try:
                        if path in backups:
                            os.replace(backups[path], path)
                        else:
                            path.unlink()
                    except OSError:
                        old = backups.get(path)
                        kept = f"; its old content is in {old}" if old else ""
                        keep.update([old] if old else [])
                        raise OSError(
                            f"{exc}. {path} is new but the other report isn't{kept}"
                        ) from exc
                raise
        except BaseException:
            had_error = True
            raise
        finally:
            cleanup_err: Optional[OSError] = None
            for left in sorted({*staged.values(), *backups.values()} - keep):
                try:
                    left.unlink(missing_ok=True)
                except OSError as exc:
                    if cleanup_err is None:
                        cleanup_err = exc
            if cleanup_err is not None and not had_error:
                raise cleanup_err


def _canonical_name(name: str) -> str:
    """Case- and decomposition-folded filename for collision screening."""

    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def _same_physical_target(a: Path, b: Path, *, both_outputs: bool = False) -> bool:
    """True when ``a`` and ``b`` point to the same physical file or output slot.

    Only ``FileNotFoundError`` is treated as non-existence; unexpected
    filesystem errors (e.g. ``EIO``, ``EACCES``) propagate so the CLI stops
    instead of risking an overwrite.
    """

    if a.resolve() == b.resolve():
        return True
    try:
        if os.path.samefile(a, b):
            return True
    except FileNotFoundError:
        pass
    try:
        same_parent = os.path.samefile(a.parent, b.parent)
    except FileNotFoundError:
        same_parent = False
    if same_parent:
        if a.name == b.name:
            return True
        if both_outputs and _canonical_name(a.name) == _canonical_name(b.name):
            return True
    return False


def _outputs(args: argparse.Namespace) -> dict[str, Path]:
    """The report paths, refused when one would replace an input or the other."""

    named = {"json": args.out_json, "html": args.out_html}
    out = {kind: Path(p) for kind, p in named.items() if p}
    inputs = [
        Path(p)
        for p in (args.spec, args.arrivals, args.destination, args.worker_log)
        if p
    ]
    accepted: list[Path] = []
    for path in out.values():
        if path.is_dir() or not path.parent.is_dir():
            raise ValueError(f"{path} can't be written: no such folder, or it is one")
        if any(_same_physical_target(path, inp) for inp in inputs) or any(
            _same_physical_target(path, prev, both_outputs=True) for prev in accepted
        ):
            raise ValueError(f"{path} is already an input or the other report")
        accepted.append(path)
    return out


def _now(text: Optional[str]) -> datetime:
    if not text:
        return datetime.now(timezone.utc)
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("--now needs a time zone, such as 2026-03-02T17:00:00Z")
    return moment


def cmd_expected_reconcile(args: argparse.Namespace) -> int:
    from openadapt_flow.expected_work import (
        ExpectedWorkSpec,
        SnapshotDestinationReader,
        assemble_report,
        load_rows,
        parse_worker_claims,
        reconcile_arrivals,
        render_html,
    )
    from openadapt_flow.expected_work.report_html import summary_line

    try:
        outputs = _outputs(args)
        now = _now(args.now)
        spec = ExpectedWorkSpec.load(args.spec)
        arrivals = load_rows(args.arrivals, wrapper="arrivals")
        if not arrivals:
            raise ValueError("the arrival list is empty, so nothing can be accounted")
        accounting = reconcile_arrivals(
            spec,
            arrivals,
            SnapshotDestinationReader.load(spec, args.destination),
            now=now,
        )
        # Opened only now, so nothing a worker wrote can reach the accounting.
        claims = (
            parse_worker_claims(load_rows(args.worker_log, wrapper="claims"))
            if args.worker_log
            else None
        )
        report = assemble_report(
            accounting,
            worker_claims=claims,
            sample_size=args.sample_size,
            seed=args.seed,
        )
        texts = {
            "json": report.model_dump_json(indent=2) + "\n",
            "html": render_html(report),
        }
        _publish({path: texts[kind] for kind, path in outputs.items()})
    except (OSError, ValueError, OverflowError) as exc:
        print(f"expected-reconcile: {exc}", file=sys.stderr)
        return 3
    print(summary_line(report))
    records = report.accounting.unmatched_destination_records
    print(
        "Unmatched destination records: "
        + ("not checked" if records is None else str(len(records)))
    )
    unsure = report.accounting.uncertain_destination_records
    if unsure:
        print(f"Records with no certain arrival: {len(unsure)}")
    if report.worker_overlay is not None:
        print(f"False worker completion claims: {report.false_completion_items}")
    print(f"Spot check: {report.spot_check.spot_check_status}")
    return 1 if report.needs_attention else 0
