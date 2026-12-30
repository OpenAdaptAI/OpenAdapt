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
import hashlib
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX path
    msvcrt = None  # type: ignore[assignment]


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

    On POSIX, locks each output parent directory in canonical order via
    ``fcntl.flock``: creates zero extra files, is immune to case-insensitive
    filename aliases (``r.json`` vs ``R.JSON``), symlinks, and ``TMPDIR``
    differences, and is released automatically by the kernel on crash.
    On Windows, locks an output-adjacent lock file via ``msvcrt.locking``
    using case-folded canonical paths.
    """

    if len(paths) <= 1:
        yield
        return
    dirs = sorted({p.parent.resolve() for p in paths}, key=str)
    if fcntl is not None:
        fds: list[int] = []
        try:
            for directory in dirs:
                fd = os.open(str(directory), os.O_RDONLY)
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
    if msvcrt is not None:  # pragma: no cover - Windows path
        canonical = sorted(
            os.path.normcase(str(p.parent.resolve() / p.name)) for p in paths
        )
        lock_key = hashlib.sha256("\n".join(canonical).encode("utf-8")).hexdigest()[:16]
        lock_path = dirs[0] / f".expected-reconcile.{lock_key}.lock"
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)
        return
    yield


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


def _outputs(args: argparse.Namespace) -> dict[str, Path]:
    """The report paths, refused when one would replace an input or the other."""

    named = {"json": args.out_json, "html": args.out_html}
    out = {kind: Path(p) for kind, p in named.items() if p}
    given = [args.spec, args.arrivals, args.destination, args.worker_log]
    taken = {Path(p).resolve() for p in given if p}
    for path in out.values():
        if path.resolve() in taken:
            raise ValueError(f"{path} is already an input or the other report")
        if path.is_dir() or not path.parent.is_dir():
            raise ValueError(f"{path} can't be written: no such folder, or it is one")
        taken.add(path.resolve())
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
